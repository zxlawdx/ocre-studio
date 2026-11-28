"""Native file chooser, editor commands and Vela job completion events."""

from __future__ import annotations

import json
from concurrent.futures import Future
from dataclasses import asdict
from pathlib import Path
from shutil import copyfile, rmtree
from tempfile import mkdtemp
from threading import Event, RLock
from time import perf_counter

import numpy as np
from PIL import Image
from vela.core.bridge import BaseBridge
from vela.static import StaticResolver
from webview import FileDialog

from apps.editor.service import Adjustment, ImageDocument, histogram, preview, validate_regions
from apps.model_library.native import provision_models
from apps.model_library.service import KokentauModel
from apps.projects.bridge import CLASSIC_FILTERS, CatalogCommands
from apps.projects.catalog import Catalog, Session
from apps.projects.results import ResultStore
from config.composition import Workspace

TUTORIAL_IMAGES = ("serra-da-capivara.jpg", "jarro-de-malqata.jpg")

NEURAL_PRESETS = {"adaptativo", "cromatico", "combinado"}
STRUCTURAL_PRESETS = {
    "estrutural",
    "blackhat",
    "tophat",
    "hessiana_escura",
    "hessiana_clara",
    "gabor",
    "suporte_estrutural",
    "roi",
}


class EditorBridge(CatalogCommands, BaseBridge):
    """Expose explicit editor actions while keeping native paths in Python."""

    _techniques = NEURAL_PRESETS | STRUCTURAL_PRESETS

    def __init__(self, router, config, workspace: Workspace) -> None:
        super().__init__(router=router, config=config)
        self._workspace = workspace
        self._state_lock = RLock()
        self._busy = False
        self._pending: dict[str, Event] = {}
        self._initial_view = True

    def _file(self, description: str, *, save_as: str = "") -> Path | None:
        if self._window is None:
            raise RuntimeError("A janela nativa ainda não está disponível.")
        paths = self._window.create_file_dialog(
            FileDialog.SAVE if save_as else FileDialog.OPEN,
            save_filename=save_as,
            file_types=(description,),
        )
        return Path(paths[0]) if paths else None

    def _document(self) -> ImageDocument:
        if self._workspace.document is None:
            raise ValueError("Abra uma fotografia.")
        return self._workspace.document

    def _session(self) -> Session:
        catalog, photo = self._workspace.catalog, self._workspace.photo
        return (
            catalog.sessions.setdefault(photo, Session())
            if catalog and photo
            else self._workspace.standalone_view
        )

    def _scratch_store(self) -> ResultStore:
        return ResultStore(Path(self._workspace.scratch.name), flat=True)

    @staticmethod
    def _project_store(path: Path) -> ResultStore:
        return ResultStore(path.parent / f".{path.name}.dados", flat=True)

    def _checkpoint_source(self, identifier: str) -> ResultStore:
        scratch = self._scratch_store()
        try:
            scratch.find(identifier)
        except ValueError:
            if self._workspace.project_path is not None:
                return self._project_store(self._workspace.project_path)
            raise
        return scratch

    def _checkpoint_entries(self, session: Session) -> list[dict]:
        entries = []
        for identifier in session.checkpoints:
            try:
                entries.append(self._checkpoint_source(identifier).find(identifier))
            except (OSError, ValueError):
                continue
        return entries

    @staticmethod
    def _activate_result(document: ImageDocument, store: ResultStore, identifier: str) -> None:
        entry = store.find(identifier)
        if entry["source_sha256"] != document.sha256:
            raise ValueError("O resultado pertence a outra versão do original.")
        document.maps = {identifier: store.image(entry)}
        document.selected_map = identifier
        document.provenance = entry

    def _persist_checkpoints(self, path: Path, sessions) -> None:
        if self._pending:
            raise ValueError("Aguarde os realces em andamento antes de salvar o projeto.")
        destination = self._project_store(path)
        for session in sessions:
            for identifier in session.checkpoints:
                store = self._checkpoint_source(identifier)
                if store.directory.resolve() != destination.directory.resolve():
                    store.copy_to(destination, identifier)

    def _snapshot(self, *, include_original: bool = False) -> dict:
        document = self._document()
        image = document.render()
        snapshot = {
            "name": document.source.name,
            "width": image.width,
            "height": image.height,
            "original_width": document.original.width,
            "original_height": document.original.height,
            "processed": preview(image),
            "histogram": histogram(image),
            "maps": ["original", *document.maps],
            "map": document.selected_map,
            "history": [asdict(step) for step in document.history[: document.cursor]],
            "provenance": document.provenance,
        }
        catalog, photo = self._workspace.catalog, self._workspace.photo
        session = (
            catalog.sessions.get(photo, Session())
            if catalog and photo
            else (self._workspace.standalone_view)
        )
        checkpoints = self._checkpoint_entries(session)
        snapshot["maps"] = list(
            dict.fromkeys([*snapshot["maps"], *(entry["id"] for entry in checkpoints)])
        )
        snapshot["checkpoints"] = [
            {key: entry[key] for key in ("id", "technique", "created")} for entry in checkpoints
        ]
        snapshot.update(
            roi=session.roi,
            regions=session.regions or ([session.roi] if session.roi else []),
            active_region=session.active_region,
            view=session.view,
        )
        if catalog and photo:
            snapshot.update(photo=photo, results=self._store(photo).list(), dirty=catalog.dirty)
        if include_original:
            snapshot["original"] = preview(document.original)
        return snapshot

    def _run(self, action, *args) -> bool:
        if self._busy:
            raise ValueError("Aguarde a conclusão da operação atual.")
        self._busy = True

        def completed(future: Future) -> None:
            with self._state_lock:
                self._busy = False
                try:
                    value = future.result()
                except ModuleNotFoundError as exc:
                    module = exc.name or "desconhecido"
                    self.logger.error(f"Dependência ausente durante o processamento: {module}")
                    self.emit("ocre:result", {"error": f"Dependência ausente: {module}."})
                except FileNotFoundError:
                    self.emit(
                        "ocre:result",
                        {
                            "error": "Arquivo não encontrado. Verifique se ele foi movido ou se a unidade está conectada."
                        },
                    )
                except PermissionError:
                    self.emit(
                        "ocre:result", {"error": "Sem permissão para acessar o arquivo ou a pasta."}
                    )
                except Exception as exc:
                    self.logger.exception(f"Operação científica falhou: {type(exc).__name__}")
                    error = str(exc) if isinstance(exc, ValueError) else "Falha no processamento."
                    self.emit("ocre:result", {"error": error})
                else:
                    self.emit("ocre:result", {"result": value})

        try:
            self._workspace.jobs.submit(action, *args, on_done=completed)
        except Exception:
            self._busy = False
            raise
        return True

    def ocre_state(self) -> dict:
        """Restore displayed state after Vela navigation."""
        with self._state_lock:
            if self._busy:
                return {"busy": True}
            if self._initial_view:
                self._initial_view = False
                if self._workspace.document is None and self._workspace.catalog is None:
                    try:
                        sample = self._editor_asset("amostra-inicial.png")
                        self._workspace.document = ImageDocument.open(sample)
                    except (OSError, ValueError) as exc:
                        self.logger.warning(f"Amostra inicial indisponível: {type(exc).__name__}")
            model = self._workspace.model
            return {
                "document": self._snapshot(include_original=True)
                if self._workspace.document
                else None,
                "model": asdict(model.manifest) if model else None,
                "native_available": self._workspace.native_models.available(),
                "catalog": self._workspace.catalog.summary() if self._workspace.catalog else None,
            }

    def ocre_devices(self) -> dict:
        """Probe CUDA only when the researcher opens details."""
        try:
            import torch

            return {"cuda": torch.cuda.is_available()}
        except (ImportError, OSError, RuntimeError):
            return {"cuda": False}

    def _editor_asset(self, relative: str) -> Path:
        assets = StaticResolver.for_project(
            collected_root=self.config.get("static_root", "staticfiles"),
        )
        return assets.resolve_collected(f"editor/{relative}")

    def _load_photo(self, path: Path) -> dict:
        document = ImageDocument.open(path)
        catalog = self._workspace.catalog
        if catalog and document.source.resolve().is_relative_to(catalog.root):
            key = document.source.resolve().relative_to(catalog.root).as_posix()
            if key not in catalog.photos:
                catalog.photos = sorted([*catalog.photos, key], key=str.casefold)
                catalog.dirty = True
            return self._load_catalog_photo(key, document)
        else:
            self._workspace.photo = None
            self._workspace.standalone_view = Session()
            if catalog is None:
                self._workspace.project_path = None
        self._workspace.document = document
        return {"document": self._snapshot(include_original=True)}

    def ocre_open(self) -> bool:
        """Select a photograph in a native file dialog."""
        with self._state_lock:
            path = self._file("Fotografias (*.jpg;*.jpeg;*.png;*.tif;*.tiff;*.webp)")
            return self._run(self._load_photo, path) if path else False

    def ocre_open_example(self, name: str) -> bool:
        """Open one of the bundled public photographs in the editor."""
        if name not in TUTORIAL_IMAGES:
            raise ValueError("Exercício desconhecido.")
        with self._state_lock:
            return self._run(self._load_photo, self._editor_asset(f"tutorial/{name}"))

    def ocre_practice_project(self) -> bool:
        """Create a writable project with the two credited teaching photographs."""
        with self._state_lock:
            parent = self._folder()
            if parent is None:
                return False

            def create() -> dict:
                path = Path(mkdtemp(prefix="Ocre-Pratica-", dir=parent))
                try:
                    for filename in (*TUTORIAL_IMAGES, "proveniencia.json"):
                        copyfile(self._editor_asset(f"tutorial/{filename}"), path / filename)
                    catalog = Catalog.scan(
                        path, recursive=False, name="Prática de realce arqueológico"
                    )
                    return {
                        **self._switch_catalog(catalog),
                        "screen": "projects",
                        "message": "Projeto de prática criado.",
                    }
                except Exception:
                    rmtree(path, ignore_errors=True)
                    raise

            return self._run(create)

    def ocre_install_models(self) -> bool:
        """Choose the two released archives and provision the runtime model directory."""
        with self._state_lock:
            weights = self._file("Checkpoints Kokentau (*.zip)")
            metadata = self._file("Metadados Kokentau (*.zip)") if weights else None
            if metadata is None:
                return False

            def install() -> dict:
                registry = self._workspace.native_models
                with self._workspace.inference_lock:
                    provision_models(weights, metadata, registry.directory)
                    registry.clear()
                return {
                    "native_available": registry.available(),
                    "message": "Modelos Kokentau instalados.",
                }

            return self._run(install)

    def ocre_load_model(self, device: str) -> bool:
        """Load a local V7 checkpoint pair and V8 metadata archive."""
        with self._state_lock:
            weights = self._file("Pacote de checkpoints V7 (*.zip)")
            metadata = self._file("Pacote de metadados V8 (*.zip)") if weights else None
            if metadata is None:
                return False

            def load() -> dict:
                model = KokentauModel.load(weights, metadata, device)
                self._workspace.model = model
                return {"model": asdict(model.manifest)}

            return self._run(load)

    def _region_mask(self, document: ImageDocument, region: list | str | None):
        from apps.model_library.kokentau.kokentau_v8 import auto_roi, rectmask

        pixels = np.asarray(document.original)
        mask = None
        if region == "auto":
            mask, diagnostic = auto_roi(pixels)
            if mask is None:
                raise ValueError("Nenhuma ROI automática: " + diagnostic["reason"])
        elif region == "saved":
            import cv2

            spec = self._workspace.native_models.roi_spec(document.sha256, document.source.name)
            if not spec:
                raise ValueError("Nenhuma ROI histórica para o identificador desta fotografia.")
            if "polygon" in spec:
                mask = np.zeros(pixels.shape[:2], dtype=np.uint8)
                cv2.fillPoly(mask, [np.asarray(spec["polygon"], dtype=np.int32)], 1)
                mask = mask.astype(bool)
            elif "box" in spec:
                mask = rectmask(pixels.shape, spec["box"])
            elif spec.get("aprovar_auto"):
                mask, diagnostic = auto_roi(pixels)
                if mask is None:
                    raise ValueError("Nenhuma ROI automática: " + diagnostic["reason"])
            if mask is None or not mask.any():
                raise ValueError("A ROI histórica está vazia ou não é reconhecida.")
        elif region is not None:
            rectangular = isinstance(region, list) and all(type(n) is int for n in region)
            boxes = [region] if rectangular else region
            for box in validate_regions(boxes, document.original.size):
                rectangle = rectmask(pixels.shape, box)
                mask = rectangle if mask is None else mask | rectangle
        return mask

    def _batch_filter(self, document: ImageDocument, key: str, region: list | str | None) -> None:
        start = perf_counter()
        operation, value = CLASSIC_FILTERS[key]
        source = document.original
        if region == "auto":
            mask = Image.fromarray(self._region_mask(document, region))
            bounds = mask.getbbox()
            if bounds is None:
                raise ValueError("Nenhuma região automática encontrada.")
            output = source.copy()
            filtered = Adjustment(operation, value).apply(source.crop(bounds))
            output.paste(filtered, bounds, mask.crop(bounds))
        else:
            boxes = (
                region if region and isinstance(region[0], list) else ([region] if region else None)
            )
            output = Adjustment(operation, value, regions=boxes).apply(source)
        document.maps[key] = output
        document.selected_map = key
        document.provenance = {
            "kind": "classical",
            "preset": key,
            "roi": region,
            "filter": {"name": operation, "value": value},
            "seconds": perf_counter() - start,
        }

    def _infer(
        self,
        document: ImageDocument,
        preset: str,
        strength: float,
        region: list | str | None,
        device: str,
        announce: bool = True,
        input_image: Image.Image | None = None,
    ) -> None:
        from apps.model_library.kokentau.kokentau_v8 import enhance

        if preset not in self._techniques or not 0 <= strength <= 1:
            raise ValueError("Técnica ou intensidade inválida.")
        pixels = np.asarray(document.original if input_image is None else input_image)
        mask = self._region_mask(document, region)

        start = perf_counter()
        model = None
        if preset in NEURAL_PRESETS:
            import torch

            if announce:
                self.emit("ocre:progress", {"message": "Carregando ferramentas de realce…"})
            registry = self._workspace.native_models

            def execute(requested: str) -> dict:
                nonlocal model
                model = registry.model(requested)
                if announce:
                    self.emit(
                        "ocre:progress",
                        {"message": f"Processando em {model.manifest.device.upper()}…"},
                    )
                if preset == "adaptativo":
                    return {preset: model.adaptive(pixels, mask)}
                return model.process(pixels, mask, strength)

            try:
                output = execute(device)
            except torch.cuda.OutOfMemoryError:
                if device != "auto":
                    raise ValueError("VRAM insuficiente. Selecione CPU ou uma ROI menor.") from None
                model = None
                registry.clear()
                torch.cuda.empty_cache()
                output = execute("cpu")
        else:
            if announce:
                self.emit("ocre:progress", {"message": "Calculando mapas estruturais…"})
            output = enhance(pixels, mask, forca=0.0)
            output = {name: output[name] for name in STRUCTURAL_PRESETS}

        document.maps = {
            name: Image.fromarray(values).convert("RGB")
            for name, values in output.items()
            if name != "original"
        }
        document.selected_map = preset
        document.provenance = {
            **(asdict(model.manifest) if model else {}),
            "kind": "neural" if preset == "adaptativo" else ("hybrid" if model else "classical"),
            "preset": preset,
            "strength": strength,
            "roi": region,
            "seconds": perf_counter() - start,
        }

    def _enhance_checkpoint(
        self,
        document: ImageDocument,
        preset: str,
        strength: float,
        region,
        device: str,
        *,
        announce: bool,
    ) -> dict:
        source = document.render()
        if source.size != document.original.size:
            raise ValueError(
                "Selecione uma etapa na resolução original antes de aplicar outro realce."
            )
        working = ImageDocument(document.source, document.sha256, document.original)
        previous = document.provenance if document.selected_map != "original" else {}
        pipeline = list(previous.get("pipeline", []))
        if previous and not pipeline:
            pipeline.append({key: value for key, value in previous.items() if key != "pipeline"})
        if document.cursor:
            pipeline.append(
                {"adjustments": [asdict(step) for step in document.history[: document.cursor]]}
            )
        if sum("preset" in step for step in pipeline) >= 64:
            raise ValueError("A sequência atingiu o limite de 64 realces.")
        with self._workspace.inference_lock:
            self._infer(
                working, preset, strength, region, device, announce=announce, input_image=source
            )
        if preset == "estrutural" and (previous or document.cursor):
            import cv2

            pixels = np.asarray(source)
            luminance = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
            enhanced = np.asarray(working.maps[preset])[..., 0].astype(np.int16)
            delta = enhanced - luminance
            mask = self._region_mask(document, region)
            if mask is not None:
                delta[~mask] = 0
            working.maps[preset] = Image.fromarray(
                np.clip(pixels.astype(np.int16) + delta[..., None], 0, 255).astype(np.uint8)
            )
            working.provenance["composition"] = "structural_luminance_delta"
        working.provenance["pipeline"] = [*pipeline, dict(working.provenance)]
        return self._scratch_store().save(working, base_only=True)

    def _select_checkpoint(self, document: ImageDocument, session: Session, entry: dict) -> None:
        identifier = entry["id"]
        self._activate_result(document, self._checkpoint_source(identifier), identifier)
        document.history = []
        document.cursor = 0
        if identifier not in session.checkpoints:
            session.checkpoints.append(identifier)
        session.update(document)

    def _schedule_inference(
        self,
        document: ImageDocument,
        preset: str,
        strength: float,
        region: list | str | None,
        device: str,
    ) -> bool:
        catalog, photo = self._catalog(), self._workspace.photo
        if photo in self._pending:
            raise ValueError("Esta fotografia já está sendo processada.")
        stop = Event()
        self._pending[photo] = stop
        captured = ImageDocument(
            document.source,
            document.sha256,
            document.original,
            document.maps.copy(),
            document.provenance.copy(),
            document.history.copy(),
            document.selected_map,
            document.cursor,
        )

        def process() -> dict:
            if stop.is_set():
                return {}
            entry = self._enhance_checkpoint(
                captured, preset, strength, region, device, announce=False
            )
            return {} if stop.is_set() else entry

        def completed(future: Future) -> None:
            payload = {"photo": photo, "state": "failed", "catalog": str(catalog.root)}
            try:
                entry = future.result()
            except Exception as error:
                payload["message"] = (
                    str(error) if isinstance(error, ValueError) else "Falha ao aplicar realce."
                )
                self.logger.exception(f"Processamento da fotografia falhou: {type(error).__name__}")
            else:
                payload["state"] = "done" if entry else "cancelled"
                if entry:
                    with self._state_lock:
                        session = catalog.sessions.setdefault(photo, Session())
                        identifier = entry["id"]
                        session.checkpoints.append(identifier)
                        session.result = identifier
                        session.history = []
                        session.cursor = 0
                        session.sha256 = document.sha256
                        catalog.dirty = True
                        if self._workspace.photo == photo and self._workspace.document is not None:
                            try:
                                self._select_checkpoint(self._workspace.document, session, entry)
                                payload["document"] = self._snapshot()
                            except (OSError, ValueError):
                                payload["message"] = (
                                    "Reabra a fotografia para exibir o realce concluído."
                                )
            finally:
                with self._state_lock:
                    self._pending.pop(photo, None)
            self.emit("ocre:photo-processing", payload)

        try:
            self._workspace.inference_jobs.submit(process, on_done=completed)
        except Exception:
            self._pending.pop(photo, None)
            raise
        return False

    def ocre_cancel_photo(self, photo: str) -> bool:
        """Discard an outstanding individual result if it has not been written."""
        with self._state_lock:
            if photo not in self._pending:
                return False
            self._pending[photo].set()
            return True

    def ocre_infer(
        self, preset: str, strength: float, region: list | str | None, device: str
    ) -> bool:
        """Apply a realce on top of the result currently displayed."""
        with self._state_lock:
            document = self._document()
            if self._workspace.catalog and self._workspace.photo:
                return self._schedule_inference(document, preset, strength, region, device)

            def process() -> dict:
                entry = self._enhance_checkpoint(
                    document, preset, strength, region, device, announce=True
                )
                self._select_checkpoint(document, self._session(), entry)
                return {
                    "document": self._snapshot(),
                    "message": "Realce aplicado. Use Salvar imagem para guardar esta etapa.",
                }

            return self._run(process)

    def ocre_edit(self, operation: str, value: str | float, regions: list | None = None) -> bool:
        """Adjust rendering, select a map, or move through adjustment history."""
        with self._state_lock:
            document = self._document()
            if self._workspace.photo in self._pending:
                raise ValueError("Aguarde o realce em andamento antes de editar esta foto.")

            def edit() -> dict:
                if operation == "map":
                    session = self._session()
                    if value in session.checkpoints:
                        self._select_checkpoint(
                            document, session, self._checkpoint_source(value).find(value)
                        )
                    elif value == "original" or value in document.maps:
                        document.selected_map = value
                        document.history = []
                        document.cursor = 0
                        if value == "original":
                            document.provenance = {}
                    else:
                        raise ValueError("Etapa indisponível.")
                elif operation.startswith("set:"):
                    document.add(Adjustment(operation[4:], float(value), replace=True))
                elif operation == "paste":
                    if not isinstance(value, list) or len(value) + document.cursor > 64:
                        raise ValueError("Ajustes copiados excedem o limite do histórico.")
                    pending = [Adjustment(**item) for item in value]
                    for step in pending:
                        validate_regions(step.regions or [], document.original.size)
                        Adjustment(step.name, step.value).apply(Image.new("RGB", (2, 2)))
                    for step in pending:
                        document.add(step)
                elif operation == "history" and type(value) is int:
                    document.cursor = max(0, min(len(document.history), value))
                elif operation == "undo":
                    document.cursor = max(0, document.cursor - 1)
                elif operation == "redo":
                    document.cursor = min(len(document.history), document.cursor + 1)
                elif operation == "reset":
                    document.history = []
                    document.cursor = 0
                    document.selected_map = "original"
                    document.provenance = {}
                else:
                    document.add(Adjustment(operation, float(value), regions=regions))
                self._record(document)
                return {"document": self._snapshot()}

            return self._run(edit)

    def ocre_project(self, action: str) -> bool:
        """Save or reopen a versioned .ocre file through native dialogs."""
        with self._state_lock:
            if action in {"save", "save-as"}:
                catalog = self._workspace.catalog
                document = self._workspace.document
                if catalog is None and document is None:
                    raise ValueError("Abra um projeto ou uma fotografia.")
                path = (
                    self._workspace.project_path
                    if self._workspace.project_path and action == "save"
                    else self._file("Projeto Ocre (*.ocre)", save_as="projeto.ocre")
                )
                if path is None:
                    return False

                def save() -> dict:
                    if path.suffix.lower() != ".ocre":
                        raise ValueError("Use a extensão .ocre no nome do projeto.")
                    if catalog is not None:
                        self._persist_checkpoints(path, catalog.sessions.values())
                        catalog.queue = self._workspace.batch.snapshot()["tasks"]
                        catalog.save(path)
                        self._workspace.project_path = path
                        return {
                            "catalog": catalog.summary(),
                            "message": "Projeto salvo.",
                            "recent": self._remember(catalog),
                        }
                    if path.resolve() == document.source.resolve():
                        raise ValueError("O projeto não pode sobrescrever a fotografia.")
                    session = self._workspace.standalone_view
                    self._persist_checkpoints(path, [session])
                    self._workspace.projects.save(
                        path,
                        document,
                        {
                            "regions": session.regions,
                            "active": session.active_region,
                            "view": session.view,
                            "checkpoints": session.checkpoints,
                        },
                    )
                    self._workspace.project_path = path
                    return {
                        "message": "Projeto salvo.",
                        "recent": self._remember_single(path, document),
                    }

                return self._run(save)
            if action != "open":
                raise ValueError("Ação de projeto inválida.")
            path = self._file("Projeto Ocre (*.ocre)")
            if path is None:
                return False

            return self._run(self._load_project, path)

    def _remember_single(self, path: Path, document: ImageDocument) -> list[dict]:
        try:
            self._workspace.recent.remember_file(path, path.stem, document.source.parent, 1)
        except OSError as error:
            self.logger.warning(f"Falha ao atualizar projetos recentes: {type(error).__name__}")
        return self.ocre_recent()

    def _load_project(self, path: Path) -> dict:
        if path.stat().st_size > 32 * 1024**2:
            raise ValueError("O projeto excede o tamanho permitido.")
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") == 2:
            catalog = Catalog.open(path, data)
            result = self._switch_catalog(catalog)
            if catalog.active_photo:
                try:
                    result.update(self._load_catalog_photo(catalog.active_photo), screen="editor")
                except (OSError, ValueError) as error:
                    result.update(
                        screen="projects",
                        message=f"Projeto aberto. Fotografia ativa indisponível: {error}",
                    )
            return {**result, "recent": self._remember(catalog)}
        document, provenance, selected = self._workspace.projects.open(path)
        selection = data.get("selection", {})
        if not isinstance(selection, dict):
            raise ValueError("Seleção do projeto inválida.")
        checkpoints = selection.get("checkpoints", [])
        if selected in checkpoints:
            self._activate_result(document, self._project_store(path), selected)
        elif provenance and selected != "original":
            hashes = ("grade_sha256", "adaptive_sha256")
            if any(key in provenance for key in hashes):
                model = self._workspace.native_models.model("auto")
                if any(getattr(model.manifest, key) != provenance.get(key) for key in hashes):
                    raise ValueError("O par nativo não corresponde aos hashes do projeto.")
            with self._workspace.inference_lock:
                self._infer(
                    document,
                    provenance.get("preset", "combinado"),
                    provenance["strength"],
                    provenance["roi"],
                    "auto",
                )
        if selected != "original" and selected not in document.maps:
            raise ValueError("O projeto referencia um mapa indisponível.")
        document.selected_map = selected
        regions = validate_regions(selection.get("regions", []), document.original.size)
        active = selection.get("active", 0)
        view = selection.get("view", {})
        if (
            type(active) is not int
            or not 0 <= active < max(1, len(regions))
            or not isinstance(view, dict)
        ):
            raise ValueError("Seleção do projeto inválida.")
        state = self._switch_catalog(None)
        self._workspace.document = document
        self._workspace.project_path = path
        self._workspace.standalone_view = Session(
            checkpoints=checkpoints,
            roi=regions[active] if regions else None,
            regions=regions,
            active_region=active,
            view=view,
        )
        return {
            **state,
            "clear": False,
            "document": self._snapshot(include_original=True),
            "recent": self._remember_single(path, document),
        }

    def ocre_export(self) -> bool:
        """Export the displayed result without overwriting an existing file."""
        with self._state_lock:
            document = self._document()
            if self._workspace.photo in self._pending:
                raise ValueError("Aguarde o realce em andamento antes de salvar a imagem.")
            technique = (
                document.provenance.get("preset", "editada")
                if document.selected_map != "original" or document.cursor
                else "original"
            )
            path = self._file(
                "Imagem (*.png;*.jpg;*.tif)", save_as=f"{document.source.stem}-{technique}.png"
            )
            if path is None:
                return False

            def export() -> dict:
                try:
                    document.export(path if path.suffix else path.with_suffix(".png"))
                except FileExistsError as exc:
                    raise ValueError("Já existe um arquivo com esse nome.") from exc
                return {
                    "message": f"Imagem salva em {path if path.suffix else path.with_suffix('.png')}."
                }

            return self._run(export)
