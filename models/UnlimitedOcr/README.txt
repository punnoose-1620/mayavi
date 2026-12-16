Receipt OCR on Ubuntu without NVIDIA CUDA
-----------------------------------------
Install Tesseract on the Mayavi host (no neural OCR checkpoint needed):

  sudo apt install tesseract-ocr tesseract-ocr-eng

For Swedish receipts, also install tesseract-ocr-swe and set
MAYAVI_RECEIPT_OCR_LANGUAGE=eng+swe in Mayavi's .env. The default is eng.
For HEIC/HEIF photos, install pillow-heif in the Mayavi virtualenv, or send JPEG.

Optional Baidu Unlimited-OCR checkpoint (NVIDIA CUDA)
----------------------------------------------------
Prefer the official checkpoint when a supported NVIDIA CUDA runtime is installed.
Set MAYAVI_OCR_DIR to the snapshot directory using an absolute host path, or put
the snapshot under UnlimitedOcr/ in MODELS_DIR, BACKUP_MODELS_DIR, or repo models/.
Do not use a Windows drive letter in the Ubuntu .env. Mayavi does not download
the checkpoint automatically. To download the single-file checkpoint (~6.7 GB)
and accompanying code and configuration, from the Mayavi repo root:

  hf download baidu/Unlimited-OCR --include "*.py" --include "*.json" --include "model.safetensors" --local-dir models/UnlimitedOcr

Install the OCR dependencies in the Mayavi virtualenv using the upstream model
card's compatible Transformers and CUDA PyTorch versions:
https://huggingface.co/baidu/Unlimited-OCR

Expenses rejects photo uploads if no receipt OCR backend is ready. A typed
expense does not need OCR. Receipt OCR failures go to the audit log (mirrored
to MongoDB when configured) without the image, receipt text, or note.
