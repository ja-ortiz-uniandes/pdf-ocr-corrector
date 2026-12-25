# Samples

Generated PDFs are not committed to the repo (see `.gitignore`). Build the test
file yourself, from the main project folder:

```
# Windows
.runtime\env\python make_sample.py
# macOS / Linux
.runtime/env/bin/python make_sample.py
```

That writes `sample_missing_ocr.pdf` here: four A4 pages that each mix a real,
already-searchable text layer with a grey block that was flattened to an image.
On pages 1 and 2 the block has **no** text behind it; on pages 3 and 4 it has wrong
hidden text. Those are the situations this tool fixes. Open it in the app, drag a box over a grey block, and save.

Any other PDF works just as well; nothing in the app depends on this sample.
