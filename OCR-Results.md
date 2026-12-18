# OCR regression results

Measured on the existing `spacegoat-validation/current-chat-crop.png`, preserved as `tests/fixtures/fisch-chat.png`. Ground truth was transcribed from the image into `fisch-chat.expected.json`: six catches; the catch-streak notification is not a catch. Both engines received the same image with scale 2. Tesseract used PSM 6; RapidOCR used its built-in detector. Values are one measured read pass after engine creation; model initialization is excluded. Latency varies by hardware.

An exact match requires username, species, rarity, numeric weight, ordered modifiers and perfect-catch status all to match. ?Missed/incorrect? counts ground-truth catches without an exact match. ?Incorrect records? includes wrong identities/fields, not just invented extra announcements. Malformed records are rejected rather than repaired by guessing.

| Engine | Preprocessing | Exact / 6 | Missed/incorrect | Incorrect records | OCR ms |
| --- | --- | --- | --- | --- | --- |
| tesseract | Color | 6 | 0 | 0 | 866 |
| tesseract | Contrast | 4 | 2 | 1 | 507 |
| tesseract | Grayscale | 5 | 1 | 1 | 509 |
| tesseract | Threshold | 3 | 3 | 2 | 507 |
| tesseract | Red | 4 | 2 | 1 | 516 |
| tesseract | Green | 3 | 3 | 1 | 432 |
| tesseract | Blue | 6 | 0 | 0 | 519 |
| rapidocr | Color | 2 | 4 | 1 | 5451 |
| rapidocr | Contrast | 1 | 5 | 3 | 5328 |
| rapidocr | Grayscale | 2 | 4 | 2 | 3038 |
| rapidocr | Threshold | 2 | 4 | 1 | 3897 |
| rapidocr | Red | 1 | 5 | 3 | 5314 |
| rapidocr | Green | 2 | 4 | 2 | 5053 |
| rapidocr | Blue | 3 | 3 | 2 | 5280 |

**Default for new configurations: Tesseract + Color.** This preserved colored text better than grayscale/threshold on this fixture. Blue-channel isolation also matched all six with Tesseract, but a single screenshot does not justify discarding other text colors globally. Existing capture settings are preserved on migration.

RapidOCR Color parsed three records: two exact and one with a misread but syntactically valid username. Other messages contained a hyphen substituted for an underscore or letters substituted into weights (`9.o`, `O.4`) and were rejected. These results are exposed rather than silently correcting identities or numbers. Hybrid fallback can flag engine disagreement, but cannot guarantee correctness or recover messages that neither engine sees.

Run `.venv\Scripts\python.exe evaluate_ocr.py --output .verification\ocr-results.json` to regenerate the full report including raw rows, parsed records and rejection reasons. The tests require the preserved Tesseract Color six-catch result and at least the two baseline RapidOCR Color matches. No new screenshot was included with the refactor specification.
