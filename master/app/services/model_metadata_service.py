import hashlib
import logging
from pathlib import Path
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from master.app.db.session import SessionLocal
from master.app.models.entities import ModelHash, ModelPath, ModelTypeDir
from shared.config import get_settings

ModelExtension = Literal["safetensors", "pt", "ckpt", "pth", "sft", "bin"]

MODEL_EXTENSIONS = {".safetensors", ".pt", ".ckpt", ".pth", ".sft", ".bin"}

MODEL_TYPE_KEYWORDS = {
    "checkpoint": ["checkpoint", "ckpt", "sd_xl", "sd15", "sdxl", "sd1.", "v1-", "v2-", "flux", "sd3"],
    "lora": ["lora", "lycoris"],
    "vae": ["vae"],
    "vae_approx": ["taesd", "vae_approx"],
    "clip": ["clip"],
    "clip_vision": ["clip_vision", "clip-vision"],
    "text_encoders": ["text_encoder", "t5", "bert", "clip_l", "clip_g"],
    "unet": ["unet"],
    "diffusion_models": ["diffusion"],
    "controlnet": ["controlnet"],
    "embeddings": ["embedding"],
    "upscale": ["esrgan", "real-esrgan", "swinir", "upscale"],
    "latent_upscale_models": ["latent_upscale"],
    "hypernetworks": ["hypernetwork"],
    "photomaker": ["photomaker"],
    "style_models": ["style_model"],
    "gligen": ["gligen"],
    "diffusers": ["diffusers"],
    "model_patches": ["model_patch"],
    "audio_encoders": ["audio_encoder"],
    "yolo": ["yolo", "yolov", "yolox"],
    "sam": ["sam", "segment"],
}


class ModelMetadataService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.settings = get_settings()
        self._type_dir_cache: dict[str, str] | None = None
        self._logger = logging.getLogger(__name__)

    def get_type_dir_map(self) -> dict[str, str]:
        if self._type_dir_cache is None:
            with SessionLocal() as session:
                rows = session.execute(select(ModelTypeDir)).scalars().all()
                self._type_dir_cache = {row.model_type: row.relative_dir for row in rows}
        return self._type_dir_cache

    def extract_model_filenames(self, workflow_json: dict) -> list[str]:
        filenames: list[str] = []
        seen: set[str] = set()

        def add_filename(value: object) -> None:
            if not isinstance(value, str):
                return
            text = value.strip()
            if not text:
                return
            ext = "." + text.rsplit(".", 1)[-1].lower() if "." in text else ""
            if ext not in MODEL_EXTENSIONS:
                return
            if text in seen:
                return
            seen.add(text)
            filenames.append(text)

        raw = workflow_json.get("required_models")
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str):
                    add_filename(item)
                elif isinstance(item, dict):
                    add_filename(item.get("name"))

        nodes = workflow_json.get("nodes")
        if isinstance(nodes, list):
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                inputs = node.get("inputs")
                if isinstance(inputs, dict):
                    for key, value in inputs.items():
                        key_lower = key.lower()
                        if any(
                            k in key_lower
                            for k in ["model", "ckpt", "checkpoint", "lora", "vae", "clip", "unet"]
                        ):
                            add_filename(value)

        return filenames

    def resolve_model_key(self, filename: str) -> str | None:
        row = self.db.execute(
            select(ModelHash).where(ModelHash.model_name == filename, ModelHash.status == "active")
        ).scalar_one_or_none()

        if row:
            return f"{row.relative_dir}/{row.model_name}:{row.file_hash}"

        type_dir_map = self.get_type_dir_map()
        model_type = self._infer_model_type(filename)
        relative_dir = type_dir_map.get(model_type, model_type + "s")

        return f"{relative_dir}/{filename}"

    def _infer_model_type(self, filename: str) -> str:
        filename_lower = filename.lower()
        for model_type, keywords in MODEL_TYPE_KEYWORDS.items():
            if any(kw in filename_lower for kw in keywords):
                return model_type
        return "checkpoint"

    def resolve_required_models(self, workflow_json: dict) -> list[str]:
        filenames = self.extract_model_filenames(workflow_json)
        result: list[str] = []
        for filename in filenames:
            model_key = self.resolve_model_key(filename)
            if model_key:
                result.append(model_key)
        return result

    def upsert_model_metadata(
        self,
        model_name: str,
        model_type: str,
        file_hash: str,
        source_path: str,
        size_bytes: int,
        relative_dir: str | None = None,
        cover_image: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        created_by: str | None = None,
    ) -> ModelHash:
        path_row = self.db.execute(
            select(ModelPath).where(ModelPath.file_hash == file_hash)
        ).scalar_one_or_none()

        if path_row is None:
            path_row = ModelPath(
                file_hash=file_hash,
                source_path=source_path,
                size_bytes=size_bytes,
            )
            self.db.add(path_row)

        if relative_dir is None:
            type_dir_map = self.get_type_dir_map()
            relative_dir = type_dir_map.get(model_type, model_type + "s")

        hash_row = self.db.execute(
            select(ModelHash).where(ModelHash.model_name == model_name)
        ).scalar_one_or_none()

        if hash_row is None:
            hash_row = ModelHash(
                model_name=model_name,
                model_type=model_type,
                file_hash=file_hash,
                relative_dir=relative_dir,
                status="active",
                cover_image=cover_image,
                description=description,
                tags=tags,
                created_by=created_by,
            )
            self.db.add(hash_row)
        else:
            hash_row.model_type = model_type
            hash_row.file_hash = file_hash
            hash_row.relative_dir = relative_dir
            hash_row.status = "active"
            if cover_image is not None:
                hash_row.cover_image = cover_image
            if description is not None:
                hash_row.description = description
            if tags is not None:
                hash_row.tags = tags
            if created_by is not None:
                hash_row.created_by = created_by

        self.db.commit()
        return hash_row

    def calculate_file_hash(self, file_path: Path, chunk_size: int = 8 * 1024 * 1024) -> str:
        sha256 = hashlib.sha256()
        file_size = file_path.stat().st_size
        
        if file_size > 100 * 1024 * 1024:
            try:
                import mmap
                with open(file_path, "rb") as f:
                    with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                        offset = 0
                        while offset < file_size:
                            chunk = mm[offset:offset + chunk_size]
                            sha256.update(chunk)
                            offset += chunk_size
                return sha256.hexdigest()
            except Exception:
                pass
        
        with open(file_path, "rb") as f:
            while chunk := f.read(chunk_size):
                sha256.update(chunk)
        return sha256.hexdigest()

    def scan_model_directory(
        self, model_root: str | Path | None = None, model_type: str | None = None
    ) -> dict:
        if model_root is None:
            model_root = self.settings.storage.STORAGE_FILE_MODEL_ROOT
            if not model_root:
                model_root = Path.cwd() / "models"
            else:
                model_root = Path(model_root)
        else:
            model_root = Path(model_root)

        if not model_root.exists():
            return {"scanned": 0, "new_models": [], "skipped": 0, "missing_models": [], "errors": []}

        type_dir_map = self.get_type_dir_map()
        scanned = 0
        skipped = 0
        new_models: list[dict] = []
        missing_models: list[dict] = []
        errors: list[str] = []

        existing_paths: set[str] = set()
        all_paths = self.db.execute(select(ModelPath)).scalars().all()
        for path_row in all_paths:
            existing_paths.add(path_row.source_path)

        has_type_dirs = any((model_root / rel_dir).exists() for rel_dir in type_dir_map.values())

        scanned_file_paths: set[str] = set()

        if has_type_dirs:
            for model_t, rel_dir in type_dir_map.items():
                if model_type and model_t != model_type:
                    continue
                type_dir = model_root / rel_dir
                if not type_dir.exists():
                    continue

                for file_path in type_dir.rglob("*"):
                    if not file_path.is_file():
                        continue
                    ext = file_path.suffix.lower()
                    if ext not in MODEL_EXTENSIONS:
                        continue

                    scanned += 1
                    source_path = str(file_path)
                    scanned_file_paths.add(source_path)

                    if source_path in existing_paths:
                        skipped += 1
                        continue

                    try:
                        size_bytes = file_path.stat().st_size
                        model_name = file_path.name
                        
                        cache_root = self.settings.storage.STORAGE_FILE_MODEL_ROOT
                        relative_path = None
                        if cache_root:
                            cache_root_path = Path(cache_root)
                            try:
                                relative_path = str(Path(source_path).relative_to(cache_root_path))
                            except ValueError:
                                relative_path = source_path

                        new_models.append({
                            "model_name": model_name,
                            "model_type": model_t,
                            "source_path": source_path,
                            "relative_path": relative_path,
                            "size_bytes": size_bytes,
                            "relative_dir": rel_dir,
                        })
                    except Exception as e:
                        errors.append(f"{file_path.name}: {str(e)}")
                        self._logger.error(f"Failed to scan model {file_path.name}: {e}")
        else:
            for file_path in model_root.rglob("*"):
                if not file_path.is_file():
                    continue
                ext = file_path.suffix.lower()
                if ext not in MODEL_EXTENSIONS:
                    continue

                scanned += 1
                source_path = str(file_path)
                scanned_file_paths.add(source_path)

                if source_path in existing_paths:
                    skipped += 1
                    continue

                try:
                    size_bytes = file_path.stat().st_size
                    model_name = file_path.name
                    inferred_type = model_type or self._infer_model_type(model_name)
                    relative_dir = type_dir_map.get(inferred_type, inferred_type + "s")
                    
                    cache_root = self.settings.storage.STORAGE_FILE_MODEL_ROOT
                    relative_path = None
                    if cache_root:
                        cache_root_path = Path(cache_root)
                        try:
                            relative_path = str(Path(source_path).relative_to(cache_root_path))
                        except ValueError:
                            relative_path = source_path

                    new_models.append({
                        "model_name": model_name,
                        "model_type": inferred_type,
                        "source_path": source_path,
                        "relative_path": relative_path,
                        "size_bytes": size_bytes,
                        "relative_dir": relative_dir,
                    })
                except Exception as e:
                    errors.append(f"{file_path.name}: {str(e)}")
                    self._logger.error(f"Failed to scan model {file_path.name}: {e}")

        for path_row in all_paths:
            if path_row.source_path not in scanned_file_paths:
                hash_row = self.db.execute(
                    select(ModelHash).where(ModelHash.file_hash == path_row.file_hash)
                ).scalar_one_or_none()
                if hash_row:
                    missing_models.append({
                        "model_name": hash_row.model_name,
                        "model_type": hash_row.model_type,
                        "source_path": path_row.source_path,
                        "file_hash": path_row.file_hash,
                        "status": hash_row.status,
                    })

        return {"scanned": scanned, "new_models": new_models, "skipped": skipped, "missing_models": missing_models, "errors": errors}

    def create_pending_model(
        self,
        model_name: str,
        model_type: str,
        file_hash: str,
        source_path: str,
        size_bytes: int,
        relative_dir: str,
    ) -> ModelHash:
        path_row = self.db.execute(
            select(ModelPath).where(ModelPath.file_hash == file_hash)
        ).scalar_one_or_none()

        if path_row is None:
            path_row = ModelPath(
                file_hash=file_hash,
                source_path=source_path,
                size_bytes=size_bytes,
            )
            self.db.add(path_row)

        hash_row = ModelHash(
            model_name=model_name,
            model_type=model_type,
            file_hash=file_hash,
            relative_dir=relative_dir,
            status="pending",
        )
        self.db.add(hash_row)
        self.db.commit()
        return hash_row

    def create_pending_model_from_scan(
        self,
        model_name: str,
        model_type: str,
        source_path: str,
        size_bytes: int,
        relative_dir: str,
    ) -> ModelHash:
        file_hash = self.calculate_file_hash(Path(source_path))
        
        path_row = self.db.execute(
            select(ModelPath).where(ModelPath.file_hash == file_hash)
        ).scalar_one_or_none()

        if path_row is None:
            path_row = ModelPath(
                file_hash=file_hash,
                source_path=source_path,
                size_bytes=size_bytes,
            )
            self.db.add(path_row)

        hash_row = ModelHash(
            model_name=model_name,
            model_type=model_type,
            file_hash=file_hash,
            relative_dir=relative_dir,
            status="pending",
        )
        self.db.add(hash_row)
        self.db.commit()
        return hash_row

    def list_models(
        self,
        model_type: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ModelHash]:
        query = select(ModelHash)
        if model_type:
            query = query.where(ModelHash.model_type == model_type)
        if status:
            query = query.where(ModelHash.status == status)
        query = query.order_by(ModelHash.created_at.desc()).limit(limit).offset(offset)
        return list(self.db.execute(query).scalars().all())

    def get_model_by_name(self, model_name: str) -> ModelHash | None:
        return self.db.execute(
            select(ModelHash).where(ModelHash.model_name == model_name)
        ).scalar_one_or_none()

    def delete_model(self, model_name: str) -> bool:
        row = self.get_model_by_name(model_name)
        if row is None:
            return False
        file_hash = row.file_hash
        self.db.delete(row)
        self.db.flush()
        
        other_refs = self.db.execute(
            select(ModelHash).where(ModelHash.file_hash == file_hash)
        ).scalar_one_or_none()
        
        if other_refs is None:
            path_row = self.db.execute(
                select(ModelPath).where(ModelPath.file_hash == file_hash)
            ).scalar_one_or_none()
            if path_row:
                self.db.delete(path_row)
        
        self.db.commit()
        return True

    def deactivate_model(self, model_name: str) -> bool:
        row = self.get_model_by_name(model_name)
        if row is None:
            return False
        row.status = "inactive"
        self.db.commit()
        return True
