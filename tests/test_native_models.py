from pathlib import Path

import numpy as np
import pytest

from apps.model_library.native import NativeModelRegistry


def test_missing_native_model_has_actionable_error(tmp_path: Path) -> None:
    registry = NativeModelRegistry(tmp_path)
    assert not registry.available()
    with pytest.raises(ValueError, match="Recursos nativos"):
        registry.model("cpu")


def test_provisioned_weights_change_the_hybrid_output() -> None:
    registry = NativeModelRegistry()
    if not registry.available():
        pytest.skip("Native checkpoints have not been provisioned.")
    from apps.model_library.kokentau.kokentau_v8 import enhance

    pixels = np.random.default_rng(12).integers(35, 200, (92, 112, 3), dtype=np.uint8)
    roi = np.zeros(pixels.shape[:2], dtype=bool)
    roi[6:-6, 4:-4] = True
    model = registry.model("cpu")
    assert registry.model("cpu") is model
    native = model.process(pixels, roi, block=64)
    classical = enhance(pixels, roi, block=64)
    adaptive = model.adaptive(pixels, roi, block=64)
    assert native["combinado"].shape == pixels.shape == adaptive.shape
    assert np.array_equal(native["combinado"][~roi], pixels[~roi])
    assert np.array_equal(adaptive[~roi], pixels[~roi])
    assert not np.array_equal(native["combinado"][roi], classical["combinado"][roi])


def test_frozen_registry_uses_user_data_and_honors_explicit_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from vela.database import app_data_dir

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "Ocre-Studio.exe"))
    monkeypatch.delenv("OCRE_MODEL_DIR", raising=False)
    assert NativeModelRegistry().directory == app_data_dir("Ocre-Studio") / "models/kokentau"

    override = tmp_path / "diagnostics"
    monkeypatch.setenv("OCRE_MODEL_DIR", str(override))
    assert NativeModelRegistry().directory == override


def test_structural_then_chromatic_preserves_the_first_stage(tmp_path: Path) -> None:
    from PIL import Image

    from apps.editor.service import ImageDocument
    from config.wsgi import create_app

    app = create_app()
    try:
        bridge = app.bridge
        registry = bridge._workspace.native_models
        if not registry.available():
            pytest.skip("Native checkpoints have not been provisioned.")
        source = tmp_path / "color.png"
        pixels = np.random.default_rng(17).integers(45, 190, (54, 62, 3), dtype=np.uint8)
        Image.fromarray(pixels).save(source)
        document = ImageDocument.open(source)
        session = bridge._session()
        first = bridge._enhance_checkpoint(
            document, "estrutural", 0.85, None, "cpu", announce=False
        )
        bridge._select_checkpoint(document, session, first)
        structure = np.asarray(document.render()).astype(np.int16)
        original = pixels.astype(np.int16)
        unclipped = (structure > 0).all(axis=-1) & (structure < 255).all(axis=-1)
        np.testing.assert_array_equal(
            (structure[..., 0] - structure[..., 1])[unclipped],
            (original[..., 0] - original[..., 1])[unclipped],
        )
        assert np.any(structure != original) and np.any(structure[..., 0] != structure[..., 1])
        second = bridge._enhance_checkpoint(
            document, "cromatico", 0.85, None, "cpu", announce=False
        )
        bridge._select_checkpoint(document, session, second)
        model = registry.model("cpu")
        expected = model.process(structure.astype(np.uint8), None, 0.85)["cromatico"]
        chromatic_alone = model.process(pixels, None, 0.85)["cromatico"]
        np.testing.assert_array_equal(np.asarray(document.render()), expected)
        assert not np.array_equal(expected, chromatic_alone)
        assert session.checkpoints == [first["id"], second["id"]]
    finally:
        app.stop()
