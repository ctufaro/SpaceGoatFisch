"""Repeatable real-image OCR evaluation; reports failures rather than guessing fields."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
from fisch_events import CatchParser, reconstruct
from fisch_ocr import TesseractEngine, RapidOCREngine


def evaluate(image_path, expected_path, modes, output):
    import cv2
    image = cv2.imread(str(image_path))
    if image is None:
        raise ValueError('Cannot read fixture: '+str(image_path))
    truth = json.loads(Path(expected_path).read_text(encoding='utf-8'))
    parser = CatchParser()
    report = {'fixture':str(image_path),'expected_catches':len(truth),'results':[]}
    for name,engine_type in [('tesseract',TesseractEngine),('rapidocr',RapidOCREngine)]:
        for mode in modes:
            record = {'engine':name,'preprocessing':mode,'scale':2,'segmentation':'PSM 6' if name=='tesseract' else 'RapidOCR detector'}
            try:
                result = engine_type({'preprocessing':mode,'scale':2}).read(image)
                candidates,rejected = [],[]
                for message in reconstruct(result.rows):
                    try:
                        parsed = asdict(parser.parse(message.raw_text))
                        parsed['modifiers'] = list(parsed['modifiers'])
                        parsed = {key:parsed[key] for key in ('username','species','rarity','weight_kg','modifiers','perfect_catch')}
                        candidates.append(parsed)
                    except ValueError as exc:
                        rejected.append({'raw_text':message.raw_text,'reason':str(exc)})
                remaining = list(truth)
                correct = 0
                for candidate in candidates:
                    if candidate in remaining:
                        remaining.remove(candidate)
                        correct += 1
                record.update(latency_ms=round(result.latency_ms,2),parsed_records=len(candidates),
                              exact_matches=correct,parsing_accuracy=correct/len(truth),
                              missed_or_incorrect_messages=len(remaining),false_positive_or_incorrect_records=len(candidates)-correct,
                              catches=candidates,rejected=rejected,raw_rows=[r.text for r in result.rows])
            except Exception as exc:
                record['error'] = str(exc)
            report['results'].append(record)
    Path(output).write_text(json.dumps(report,indent=2),encoding='utf-8')
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image',type=Path,default=Path('tests/fixtures/fisch-chat.png'))
    parser.add_argument('--expected',type=Path,default=Path('tests/fixtures/fisch-chat.expected.json'))
    parser.add_argument('--modes',nargs='+',default=['Color','Contrast','Grayscale','Threshold','Red','Green','Blue'])
    parser.add_argument('--output',default='ocr-regression-results.json')
    args = parser.parse_args()
    report = evaluate(args.image,args.expected,args.modes,args.output)
    for result in report['results']:
        print(result['engine'],result['preprocessing'],result.get('exact_matches','ERROR'),result.get('latency_ms',''),result.get('error',''))
