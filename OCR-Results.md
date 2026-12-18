# Catalog-based OCR regression results

The preserved `tests/fixtures/fisch-chat.png` contains six catches and a catch-streak notification. Both engines received the same image at scale 2; Tesseract used PSM 6 and RapidOCR used its detector. Latencies are single measured reads, excluding engine construction, and vary by hardware. LLM fallback was disabled.

The full supplied catalog corrects an earlier fixture label: Subspace is a mutation on Pufferfish, not part of the species name. `Void Wood` is missing from this catalog; that catch is retained with null species, attribute Giant, and unresolved text `Void Wood`. Ground truth retains Void Wood for the coverage comparison. The old starter-list six-match score is therefore not directly comparable to this classification benchmark.

An exact match requires username, species, rarity, weight, ordered modifiers and perfect-catch status. Missed/incorrect means a ground-truth catch without an exact match, including unresolved catalog entries. Nonmatching output records include unresolved classifications and OCR mistakes; they are not all fabricated extra catches.

| Engine | Preprocessing | Exact / 6 | Missed/incorrect | Nonmatching records | OCR ms |
| --- | --- | --- | --- | --- | --- |
| tesseract | Color | 5 | 1 | 1 | 440 |
| tesseract | Contrast | 3 | 3 | 2 | 268 |
| tesseract | Grayscale | 4 | 2 | 2 | 271 |
| tesseract | Threshold | 2 | 4 | 3 | 264 |
| tesseract | Red | 3 | 3 | 2 | 269 |
| tesseract | Green | 2 | 4 | 2 | 224 |
| tesseract | Blue | 5 | 1 | 1 | 262 |
| rapidocr | Color | 2 | 4 | 1 | 2925 |
| rapidocr | Contrast | 1 | 5 | 3 | 2728 |
| rapidocr | Grayscale | 2 | 4 | 2 | 2837 |
| rapidocr | Threshold | 1 | 5 | 2 | 2677 |
| rapidocr | Red | 1 | 5 | 3 | 2858 |
| rapidocr | Green | 2 | 4 | 2 | 2720 |
| rapidocr | Blue | 2 | 4 | 3 | 2901 |

Tesseract Color retains all six catches, resolves five exactly, and flags the catalog gap. RapidOCR Color matches two exactly; letter/number and username confusions remain. Unknown species/rarities/modifiers are preserved rather than silently invented. New catalog vocabulary fixes classification coverage; it does not change pixels or guarantee correct OCR.

Reproduce: `.venv\Scripts\python.exe evaluate_ocr.py --output .verification\catalog\ocr-results.json`. The complete JSON report includes raw OCR rows, parsed records and rejection reasons. The screenshot regression requires five catalog-resolved Tesseract matches and at least the two baseline RapidOCR matches. All model adapter tests are mocked; no external LLM was used.
