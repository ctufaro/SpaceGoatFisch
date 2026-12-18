"""Shared OCR interface. Tesseract discovery/TSV/preprocessing reused from the chat reader."""
from __future__ import annotations
from dataclasses import dataclass
import csv
import io
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from fisch_events import OCRRow, CatchParser, reconstruct, normalized

TESSERACT_INSTALL_HELP = ('Install Tesseract with English data, or configure tesseract_path. '
                          'The Windows build bundles Tesseract; source installs require it separately.')

def find_tesseract() -> str:
    found = shutil.which("tesseract")
    bundled = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "tesseract" / "tesseract.exe"
    candidates = [os.environ.get("TESSERACT_CMD", ""), str(bundled), found or ""]
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(variable)
        if root:
            candidates.append(str(Path(root) / "Tesseract-OCR" / "tesseract.exe"))
            candidates.append(str(Path(root) / "Programs" / "Tesseract-OCR" / "tesseract.exe"))
    return next((p for p in candidates if p and Path(p).is_file()), "tesseract")


def tesseract_available(executable: str = "") -> bool:
    selected = executable or find_tesseract()
    return Path(selected).is_file() or shutil.which(selected) is not None


def tesseract_bundle_files():
    """PyInstaller inputs for the Windows runtime, English data and notices."""
    executable = Path(find_tesseract()).resolve()
    if not executable.is_file():
        raise RuntimeError("Install Tesseract on the build machine before packaging")
    folder = executable.parent
    required = [folder/"tessdata"/"eng.traineddata",folder/"tessdata"/"configs"/"tsv"]
    for path in required:
        if not path.is_file():
            raise RuntimeError(f"Tesseract runtime file is missing: {path}")
    binaries = [(str(path),"tesseract") for path in [executable,*sorted(folder.glob("*.dll"))]]
    data = [(str(required[0]),"tesseract/tessdata"),(str(required[1]),"tesseract/tessdata/configs")]
    if (folder/"doc").is_dir():
        data.append((str(folder/"doc"),"tesseract/doc"))
    return binaries,data


@dataclass(frozen=True)
class OCRRead:
    lines: tuple[str, ...]
    confidence: float
    word_count: int
    line_confidences: tuple[float, ...] = ()
    boxes: tuple[tuple[float, float, float, float], ...] = ()


def parse_tsv(text: str) -> OCRRead:
    """Reassemble Tesseract words into physical rows in screen reading order."""
    rows: dict[tuple[str, ...], list[dict]] = {}
    scores = []
    for word in csv.DictReader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE):
        if word.get("level") != "5" or not (word.get("text") or "").strip():
            continue
        key = tuple(word[k] for k in ("page_num", "block_num", "par_num", "line_num"))
        rows.setdefault(key, []).append(word)
        scores.append(float(word["conf"]))
    ordered = sorted(rows.values(), key=lambda words: (min(int(w["top"]) for w in words),
                                                     min(int(w["left"]) for w in words)))
    lines = tuple(" ".join(w["text"].strip() for w in sorted(words, key=lambda w: int(w["left"])))
                  for words in ordered)
    line_scores = tuple(sum(float(w["conf"]) for w in words)/len(words) for words in ordered)
    boxes = tuple((min(int(w['left']) for w in words), min(int(w['top']) for w in words),
                   max(int(w['left'])+int(w['width']) for w in words),
                   max(int(w['top'])+int(w['height']) for w in words)) for words in ordered)
    return OCRRead(lines, sum(scores)/len(scores) if scores else 0.0, len(scores), line_scores, boxes)


def preprocess(image, mode: str, scale: int):
    import cv2
    if mode != "Color":
        # Max channel retains purple, green and gray text on a dark backdrop.
        if mode == 'Grayscale':
            gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        elif mode in ('Red','Green','Blue'):
            gray = image[:,: ,{'Blue':0,'Green':1,'Red':2}[mode]]
        else:
            gray = image.max(axis=2)
        gray = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX)
        image = 255-gray
        if mode == "Threshold":
            _, image = cv2.threshold(image, 0, 255, cv2.THRESH_BINARY+cv2.THRESH_OTSU)
    image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    border = (0, 0, 0) if mode == "Color" else 255
    return cv2.copyMakeBorder(image, 16, 16, 16, 16, cv2.BORDER_CONSTANT, value=border)


def read_chat(image, executable: str, mode: str = "Contrast", scale: int = 2,
              psm: int = 6, language: str = "eng", timeout: float = 15) -> OCRRead:
    import cv2
    success, png = cv2.imencode(".png", preprocess(image, mode, scale))
    if not success:
        raise RuntimeError("Could not encode screenshot for Tesseract")
    command = [executable, "stdin", "stdout", "-l", language, "--psm", str(psm),
               "-c", "preserve_interword_spaces=1", "tsv"]
    tessdata = Path(executable).resolve().parent / "tessdata"
    if (tessdata / f"{language}.traineddata").is_file():
        command[3:3] = ["--tessdata-dir", str(tessdata)]
    try:
        result = subprocess.run(command, input=png.tobytes(), capture_output=True, timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError as exc:
        raise RuntimeError("Tesseract was not found.\n\n"+TESSERACT_INSTALL_HELP) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Tesseract timed out after {timeout:g} seconds") from exc
    if result.returncode:
        error = result.stderr.decode("utf-8", errors="replace").strip() or "Tesseract failed"
        if "failed loading language" in error.lower() or "error opening data file" in error.lower():
            error += "\n\n"+TESSERACT_INSTALL_HELP
        raise RuntimeError(error)
    return parse_tsv(result.stdout.decode("utf-8", errors="replace"))


@dataclass(frozen=True)
class OCRResult:
    rows: tuple[OCRRow, ...]
    engine: str
    latency_ms: float
    executions: int = 1
    issues: tuple[str, ...] = ()


class TesseractEngine:
    name = 'tesseract'

    def __init__(self, config):
        self.config = config

    def read(self, image):
        began = time.perf_counter()
        scale = self.config.get('scale', 2)
        reading = read_chat(image, self.config.get('tesseract_path') or find_tesseract(),
                            self.config.get('preprocessing', 'Contrast'), scale, self.config.get('psm', 6))
        rows = tuple(OCRRow(text, tuple((value-16)/scale for value in box),
                            max(0,min(1,score/100)) if math.isfinite(score) and score >= 0 else None)
                     for text, box, score in zip(reading.lines, reading.boxes, reading.line_confidences))
        return OCRResult(rows,self.name,(time.perf_counter()-began)*1000)


class RapidOCREngine:
    name = 'rapidocr'

    def __init__(self, config):
        from rapidocr_onnxruntime import RapidOCR
        self.engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
        self.config = config

    def read(self, image):
        began = time.perf_counter()
        scale = self.config.get('scale', 2)
        output, _ = self.engine(preprocess(image,self.config.get('preprocessing','Color'),scale))
        boxes = []
        for polygon, text, confidence in output or []:
            points = list(zip(*polygon))
            score = float(confidence) if confidence is not None else None
            if score is not None and (not math.isfinite(score) or not 0 <= score <= 1):
                score = None
            boxes.append(OCRRow(text,((min(points[0])-16)/scale,(min(points[1])-16)/scale,
                                     (max(points[0])-16)/scale,(max(points[1])-16)/scale),score))
        # Reuse physical vertical overlap / left-to-right grouping, so colored
        # font fragments do not reorder username, weight and fish description.
        groups = []
        for box in sorted(boxes,key=lambda r:(r.box[1],r.box[0])):
            match = next((g for g in groups if max(0,min(g[1],box.box[3])-max(g[0],box.box[1]))/max(1,min(g[1]-g[0],box.box[3]-box.box[1])) >= .45),None)
            if match is None:
                groups.append([box.box[1],box.box[3],[box]])
            else:
                match[0],match[1] = min(match[0],box.box[1]),max(match[1],box.box[3])
                match[2].append(box)
        rows = []
        for top,bottom,fragments in sorted(groups,key=lambda g:g[0]):
            scores = [r.confidence for r in fragments if r.confidence is not None]
            rows.append(OCRRow(' '.join(r.text for r in sorted(fragments,key=lambda r:r.box[0])),
                               (min(r.box[0] for r in fragments),top,max(r.box[2] for r in fragments),bottom),
                               min(scores) if scores else None))
        return OCRResult(tuple(rows),self.name,(time.perf_counter()-began)*1000)


class HybridEngine:
    name = 'hybrid'

    def __init__(self, config, parser):
        self.config, self.parser = config, parser
        self.primary = make_engine({**config,'ocr_engine':config.get('hybrid_primary','tesseract')},parser)
        self.secondary = None

    def assessment(self, result):
        catches, questionable = [], False
        for message in reconstruct(result.rows):
            if 'caught' not in message.raw_text.casefold():
                continue
            try:
                parsed = self.parser.parse(message.raw_text)
                catches.append((parsed.username,parsed.rarity,parsed.weight_kg,normalized(message.raw_text)))
                questionable |= bool(parsed.issues) or message.confidence is None or message.confidence < self.config.get('min_confidence',.85)
            except ValueError:
                questionable = True
        return catches, questionable or not result.rows

    def read(self, image):
        began = time.perf_counter()
        primary_error = None
        try:
            first = self.primary.read(image)
            catches, questionable = self.assessment(first)
            if not questionable:
                return first
        except Exception as exc:
            primary_error = str(exc)
            first, catches = None, []
        try:
            if self.secondary is None:
                name = 'rapidocr' if self.primary.name == 'tesseract' else 'tesseract'
                self.secondary = make_engine({**self.config,'ocr_engine':name},self.parser)
            second = self.secondary.read(image)
        except Exception as exc:
            if first is None:
                raise RuntimeError(f'Both OCR engines failed: {primary_error}; {exc}') from exc
            return OCRResult(first.rows,first.engine,(time.perf_counter()-began)*1000,2,('Secondary OCR failed: '+str(exc),))
        alternate, _ = self.assessment(second)
        issues = []
        if catches and alternate and catches != alternate:
            issues.append('OCR engines disagree; inspect raw text before using this observation')
        if primary_error:
            issues.append('Primary OCR failed: '+primary_error)
        chosen = second if first is None or len(alternate)>len(catches) else first
        return OCRResult(chosen.rows,chosen.engine,(time.perf_counter()-began)*1000,2,tuple(issues))


def make_engine(config, parser=None):
    name = config.get('ocr_engine','tesseract')
    if name == 'tesseract':
        return TesseractEngine(config)
    if name == 'rapidocr':
        return RapidOCREngine(config)
    if name == 'hybrid':
        return HybridEngine(config,parser or CatchParser())
    raise ValueError('Choose tesseract, rapidocr, or hybrid')
