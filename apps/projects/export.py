"""Export stored derivatives and provenance without re-running inference."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from PIL import Image, ImageDraw, ImageOps

from apps.projects.catalog import Catalog
from apps.projects.results import FORMATS, ResultStore


def export_results(catalog: Catalog, photos: list[str], destination: Path, options: dict) -> int:
    """Save all selected versions directly in the chosen directory."""
    mode = options.get("format", "png")
    if mode not in {*FORMATS, "json", "pdf"}:
        raise ValueError("Formato de exportação inválido.")
    quality = int(options.get("quality", 92))
    max_side = int(options.get("max_side", 0))
    if not 1 <= quality <= 100 or not 0 <= max_side <= 10000:
        raise ValueError("Qualidade ou resolução inválida.")
    records = []
    for photo in dict.fromkeys(photos):
        catalog.source(photo)
        store = ResultStore(catalog.derivative_dir(photo))
        for entry in store.list():
            if options.get("favorite") and not entry.get("favorite"):
                continue
            if options.get("technique") and entry["technique"] != options["technique"]:
                continue
            records.append((photo, store, entry))
    if not records:
        raise ValueError("Nenhum resultado atende à seleção de exportação.")
    export_id = uuid4().hex[:12]
    with TemporaryDirectory(dir=destination) as temporary:
        staging = Path(temporary)
        for photo, store, entry in records:
            source = catalog.source(photo)
            stem = f"{source.stem[:72]}-{entry['technique']}-{entry['id'][:12]}-{export_id}"
            if options.get("metadata") or mode == "json":
                (staging / f"{stem}.json").write_text(
                    json.dumps(entry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
            if mode == "json":
                continue
            image = store.image(entry)
            if max_side:
                image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            if mode == "pdf":
                with Image.open(catalog.source(photo)) as baseline:
                    original = ImageOps.exif_transpose(baseline).convert("RGB")
                original.thumbnail((image.width, image.height), Image.Resampling.LANCZOS)
                sheet = Image.new(
                    "RGB",
                    (original.width + image.width + 32, max(original.height, image.height) + 50),
                    "white",
                )
                sheet.paste(original, (8, 36))
                sheet.paste(image, (original.width + 24, 36))
                draw = ImageDraw.Draw(sheet)
                draw.text((8, 10), "Original", fill="black")
                draw.text((original.width + 24, 10), "Resultado", fill="black")
                sheet.save(staging / f"{stem}.pdf", format="PDF", resolution=150)
            else:
                codec, extension = FORMATS[mode]
                image.save(staging / f"{stem}{extension}", format=codec, quality=quality)
        published = []
        try:
            for file in staging.iterdir():
                target = destination / file.name
                target.touch(exist_ok=False)
                published.append(target)
                file.replace(target)
        except OSError:
            for target in published:
                target.unlink(missing_ok=True)
            raise
    return len(records)
