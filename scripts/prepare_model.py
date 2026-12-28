"""Stage only the pinned CPU embedding model for offline tests and packaging."""
import hashlib
import os
from pathlib import Path
import shutil

MODEL = "sentence-transformers/all-MiniLM-L12-v2"
REVISION = "a50ef00143b4d5391434df20ae11632588ac25be"
TARGET = Path(__file__).resolve().parents[1] / "build" / "all-MiniLM-L12-v2"
FILES = (
    "1_Pooling/config.json", "config.json", "config_sentence_transformers.json",
    "model.safetensors", "modules.json", "README.md", "sentence_bert_config.json",
    "special_tokens_map.json", "tokenizer.json", "tokenizer_config.json", "vocab.txt",
)


def prepare():
    if (TARGET / "REVISION").is_file() and (TARGET / "REVISION").read_text().strip() == REVISION:
        if all((TARGET / item).is_file() for item in FILES):
            return verify_weights()
    from huggingface_hub import snapshot_download
    cache = os.environ.get("HF_HOME")
    source = Path(snapshot_download(MODEL, revision=REVISION, cache_dir=cache, allow_patterns=list(FILES)))
    for item in FILES:
        dest = TARGET / item
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / item, dest)
    verify_weights()
    (TARGET / "REVISION").write_text(REVISION, encoding="ascii")


def verify_weights():
    with (TARGET / "model.safetensors").open("rb") as stream:
        sha = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    if sha.hexdigest() != "d2d541e5f101695ae495eacd867a8d025ecfe8f9674fb23aa6cf93cdb60a5542":
        raise ValueError("Unexpected MiniLM weights. Check the cached snapshot.")


if __name__ == "__main__":
    prepare()
