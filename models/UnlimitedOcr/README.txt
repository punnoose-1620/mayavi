Put Baidu Unlimited-OCR weights in this folder (config.json plus the .safetensors files).

Mayavi loads them from here, or from $MODELS_DIR/UnlimitedOcr when MODELS_DIR is set.
The host does not download them. Fetch the snapshot yourself, for example:

  huggingface-cli download baidu/Unlimited-OCR --local-dir ./UnlimitedOcr

Receipt OCR also needs torch, transformers, einops, and (for iPhone photos) pillow-heif
in the same venv. CUDA is used when present; otherwise CPU.
