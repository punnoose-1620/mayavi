"""Receipt OCR readiness, local fallback, and redacted audit events."""

import json
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

import bill_image
import config
import database
import expense
import logger
import persist
import unlimited_ocr


@pytest.fixture(autouse=True)
def temp_state(tmp_path):
    config.use_temp(tmp_path)


def test_missing_photo_ocr_audits_without_processing_receipt(monkeypatch):
    events = []
    persist.bind_handle(object())
    monkeypatch.setattr(database, "createEntry", lambda _db, name, row: events.append((name, row)) or {"ok": True})
    monkeypatch.setattr(unlimited_ocr, "ready", lambda: False)
    monkeypatch.setattr(expense.shutil, "which", lambda _name: None)
    monkeypatch.setattr(bill_image, "prepare", lambda _blob: pytest.fail("unavailable OCR must not prepare a photo"))
    logger.add_listener(persist.write_audit)
    try:
        failure = expense.run_expense(
            "private receipt note", lambda _msg: None, device_id="dev_a", photo=b"private pixels",
            complete=lambda *_args, **_kw: pytest.fail("must not extract a failed photo"),
        )
    finally:
        logger.remove_listener(persist.write_audit)
        persist.bind_handle(None)
    assert not failure["ok"] and failure["notices"] == ["ocr_weights_missing"]
    assert len(events) == 1
    collection, event = events[0]
    assert collection == "audit"
    assert event["run_id"] == failure["run_id"]
    assert event["summary"] == "stage=read error=ocr_weights_missing"
    assert event["time"].tzinfo is not None
    assert "private" not in repr(event)


def test_photo_ocr_uses_tesseract_on_cpu(monkeypatch):
    monkeypatch.setattr(unlimited_ocr, "ready", lambda: True)
    monkeypatch.setattr(expense, "_unlimited_runtime", lambda: False)
    monkeypatch.setattr(expense.shutil, "which", lambda name: name)
    monkeypatch.setenv("MAYAVI_RECEIPT_OCR_LANGUAGE", "eng+swe")
    seen = []

    def run(args, **kw):
        if args == ["tesseract", "--list-langs"]:
            return SimpleNamespace(stdout="List of available languages (2):\neng\nswe\n")
        seen.append((args, kw))
        return SimpleNamespace(stdout="ICA Nacka\n\nMilk 12\n")

    monkeypatch.setattr(expense.subprocess, "run", run)
    assert expense.photo_ocr_error() == ""
    photo = BytesIO()
    Image.new("RGB", (32, 32), "white").save(photo, "JPEG")
    rows = expense._ocr_lines(photo.getvalue(), lambda _msg: None, ocr=None, ocr_text=None)
    assert rows == ["ICA Nacka", "Milk 12"]
    assert seen[0][0][2:] == ["stdout", "-l", "eng+swe", "--psm", "6"]
    assert seen[0][1]["timeout"] == 60
    monkeypatch.setenv("MAYAVI_RECEIPT_OCR_LANGUAGE", "eng+fin")
    assert expense.photo_ocr_error() == "ocr_language_unavailable"


def test_unlimited_checkpoint_requires_all_shards_and_rejects_partial_files(tmp_path, monkeypatch):
    checkpoint = tmp_path / "receipt-model"
    checkpoint.mkdir()
    monkeypatch.setattr(config, "OCR_DIR", checkpoint)
    for name in (
        "config.json", "tokenizer.json", "tokenizer_config.json", "modeling_unlimitedocr.py",
        "modeling_deepseekv2.py", "configuration_deepseek_v2.py", "deepencoder.py", "conversation.py",
    ):
        (checkpoint / name).write_text("{}", encoding="utf-8")
    assert not unlimited_ocr.ready()
    index = {"weight_map": {"a": "aaa.safetensors", "b": "bbb.safetensors"}}
    (checkpoint / "model.safetensors.index.json").write_text(json.dumps(index), encoding="utf-8")
    header = b'{"a":{"data_offsets":[0,4]}}'
    prefix = len(header).to_bytes(8, "little") + header
    (checkpoint / "aaa.safetensors").write_bytes(prefix + b"1234")
    assert not unlimited_ocr.ready()
    (checkpoint / "bbb.safetensors").write_bytes(prefix + b"12")
    assert not unlimited_ocr.ready()
    (checkpoint / "bbb.safetensors").write_bytes(prefix + b"1234")
    assert unlimited_ocr.weights_dir() == checkpoint
