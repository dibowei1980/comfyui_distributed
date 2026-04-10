import re
from typing import Any

from sqlalchemy.orm import Session

from master.app.core.errors import AppError
from master.app.repositories.webapp_repo import WebappRepository
from master.app.webapp_core.models import NodeField
from master.app.webapp_core.node_mapper import NodeMapper
from shared.timezone import isoformat_utc8, now_utc


class ExtendedNodeMapper(NodeMapper):
    def __init__(self) -> None:
        super().__init__()

    def extract_editable_fields(self, workflow: dict[str, Any]) -> list[NodeField]:
        fields = self._deduplicate_fields(super().extract_editable_fields(workflow))
        field_index = {(item.nodeId, item.fieldName): index for index, item in enumerate(fields)}
        fallback_fields = self._fallback_extract_editable_fields(workflow)
        if fallback_fields:
            for item in fallback_fields:
                key = (item.nodeId, item.fieldName)
                existing_index = field_index.get(key)
                if existing_index is not None:
                    fields[existing_index] = self._merge_field(fields[existing_index], item)
                    continue
                field_index[key] = len(fields)
                fields.append(item)
        upload_field_keys = self._upload_field_keys(workflow)
        return [item for item in fields if (item.nodeId, item.fieldName) not in upload_field_keys]

    def _fallback_extract_editable_fields(self, workflow: dict[str, Any]) -> list[NodeField]:
        fields: list[NodeField] = []
        workflow_nodes = workflow.get("nodes")
        if not isinstance(workflow_nodes, list):
            return fields
        for node in sorted(workflow_nodes, key=lambda item: item.get("id", 0)):
            node_id = str(node.get("id", ""))
            node_type = str(node.get("type", ""))
            if (
                not node_id
                or not node_type
                or node_type in self.EXCLUDED_NODE_TYPES
            ):
                continue
            linked_input_names = self._linked_input_names(node.get("inputs"))
            inputs = node.get("inputs")
            raw_type_map = self._raw_input_type_map(node_type, inputs)
            upload_field_names = self._upload_field_names(node_type, inputs)
            if isinstance(inputs, dict):
                for field_name, field_value in inputs.items():
                    if (
                        field_name in linked_input_names
                        or field_name in upload_field_names
                        or not self._is_editable_value(field_value)
                    ):
                        continue
                    fields.append(
                        NodeField(
                            nodeId=node_id,
                            nodeName=node_type,
                            fieldName=str(field_name),
                            fieldValue=field_value,
                            fieldType=self._resolve_field_type(field_value, raw_type_map.get(str(field_name))),
                            displayName=str(field_name),
                            description=str(field_name),
                            fieldData=None,
                            required=True,
                            editable=True,
                        )
                    )
            widgets_values = node.get("widgets_values")
            widget_input_specs = self._widget_input_specs(node_type, node.get("inputs"))
            if isinstance(widgets_values, dict):
                for field_name, field_value in widgets_values.items():
                    if field_name in upload_field_names or not self._is_editable_value(field_value):
                        continue
                    fields.append(
                        NodeField(
                            nodeId=node_id,
                            nodeName=node_type,
                            fieldName=str(field_name),
                            fieldValue=field_value,
                            fieldType=self._resolve_field_type(field_value, raw_type_map.get(str(field_name))),
                            displayName=str(field_name),
                            description=str(field_name),
                            fieldData=None,
                            required=False,
                            editable=True,
                        )
                    )
            if isinstance(widgets_values, list):
                for index, field_value in enumerate(widgets_values):
                    if not self._is_editable_value(field_value):
                        continue
                    field_name, raw_type = (
                        widget_input_specs[index] if index < len(widget_input_specs) else (f"widget_{index}", None)
                    )
                    if self._is_upload_raw_type(raw_type):
                        continue
                    fields.append(
                        NodeField(
                            nodeId=node_id,
                            nodeName=node_type,
                            fieldName=field_name,
                            fieldValue=field_value,
                            fieldType=self._resolve_field_type(field_value, raw_type),
                            displayName=field_name,
                            description=field_name,
                            fieldData=None,
                            required=False,
                            editable=True,
                        )
                    )
        return fields

    @staticmethod
    def _linked_input_names(inputs: Any) -> set[str]:
        if not isinstance(inputs, list):
            return set()
        linked: set[str] = set()
        for item in inputs:
            if isinstance(item, dict) and item.get("link") is not None and item.get("name"):
                linked.add(str(item["name"]))
        return linked

    def _widget_input_specs(self, node_type: str, inputs: Any) -> list[tuple[str, str | None]]:
        raw_type_map = self._raw_input_type_map(node_type, inputs)
        if not isinstance(inputs, list):
            return [(field_name, raw_type) for field_name, raw_type in raw_type_map.items()]
        widget_specs: list[tuple[str, str | None]] = []
        for item in inputs:
            if not isinstance(item, dict) or not item.get("widget"):
                continue
            widget_name = item.get("name")
            widget = item.get("widget")
            if isinstance(widget, dict) and widget.get("name"):
                widget_name = widget["name"]
            if widget_name:
                widget_specs.append((str(widget_name), raw_type_map.get(str(item.get("name") or widget_name))))
        return widget_specs

    @staticmethod
    def _is_editable_value(value: Any) -> bool:
        return value is not None and isinstance(value, (str, int, float, bool))

    @staticmethod
    def _infer_field_type(value: Any) -> str:
        if isinstance(value, bool):
            return "BOOLEAN"
        if isinstance(value, int):
            return "INT"
        if isinstance(value, float):
            return "FLOAT"
        return "STRING"

    def _resolve_field_type(self, value: Any, raw_type: str | None) -> str:
        mapped_type = self.map_field_type(raw_type) if raw_type else None
        if mapped_type and mapped_type != "STRING":
            return mapped_type
        return self._infer_field_type(value)

    def _upload_field_keys(self, workflow: dict[str, Any]) -> set[tuple[str, str]]:
        workflow_nodes = workflow.get("nodes")
        if not isinstance(workflow_nodes, list):
            return set()
        upload_keys: set[tuple[str, str]] = set()
        for node in workflow_nodes:
            node_id = str(node.get("id", ""))
            node_type = str(node.get("type", ""))
            if not node_id or not node_type:
                continue
            for field_name in self._upload_field_names(node_type, node.get("inputs")):
                upload_keys.add((node_id, field_name))
        return upload_keys

    def _upload_field_names(self, node_type: str, inputs: Any) -> set[str]:
        return {
            field_name
            for field_name, raw_type in self._raw_input_type_map(node_type, inputs).items()
            if self._is_upload_raw_type(raw_type)
        }

    def _raw_input_type_map(self, node_type: str, inputs: Any) -> dict[str, str | None]:
        raw_type_map: dict[str, str | None] = {}
        node_info = self.get_node_info(node_type)
        if node_info:
            input_types = node_info.get("input_types", {})
            all_inputs = {**input_types.get("required", {}), **input_types.get("optional", {})}
            for field_name, field_config in all_inputs.items():
                if isinstance(field_config, (list, tuple)) and field_config:
                    raw_type = field_config[0]
                    if isinstance(raw_type, str):
                        raw_type_map[str(field_name)] = raw_type
        if isinstance(inputs, list):
            for item in inputs:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                raw_type = item.get("type")
                if isinstance(raw_type, str):
                    raw_type_map.setdefault(str(item["name"]), raw_type)
        self._apply_name_based_type_overrides(inputs, raw_type_map)
        return raw_type_map

    @staticmethod
    def _apply_name_based_type_overrides(inputs: Any, raw_type_map: dict[str, str | None]) -> None:
        if not isinstance(inputs, list):
            return
        input_name_map: dict[str, str] = {}
        has_upload_input = False
        for item in inputs:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            input_name = str(item["name"])
            raw_type = item.get("type")
            if isinstance(raw_type, str):
                input_name_map[input_name.lower()] = raw_type.upper()
                if raw_type.upper().endswith("UPLOAD"):
                    has_upload_input = True
        if has_upload_input and input_name_map.get("image") == "COMBO":
            raw_type_map["image"] = "IMAGE"

    @staticmethod
    def _is_upload_raw_type(raw_type: Any) -> bool:
        if not isinstance(raw_type, str):
            return False
        return raw_type.split(",", 1)[0].strip().upper().endswith("UPLOAD")

    @staticmethod
    def _deduplicate_fields(fields: list[NodeField]) -> list[NodeField]:
        deduplicated: list[NodeField] = []
        seen: set[tuple[str, str]] = set()
        for item in fields:
            key = (item.nodeId, item.fieldName)
            if key in seen:
                continue
            deduplicated.append(item)
            seen.add(key)
        return deduplicated

    @classmethod
    def _merge_field(cls, primary: NodeField, fallback: NodeField) -> NodeField:
        field_type = cls._preferred_field_type(primary.fieldType, fallback.fieldType)
        return NodeField(
            nodeId=primary.nodeId or fallback.nodeId,
            nodeName=primary.nodeName or fallback.nodeName,
            fieldName=primary.fieldName or fallback.fieldName,
            fieldValue=primary.fieldValue if primary.fieldValue is not None else fallback.fieldValue,
            fieldType=field_type,
            displayName=primary.displayName or fallback.displayName,
            description=primary.description or fallback.description,
            fieldData=primary.fieldData if primary.fieldData is not None else fallback.fieldData,
            required=primary.required or fallback.required,
            editable=primary.editable and fallback.editable,
        )

    @staticmethod
    def _preferred_field_type(primary_type: Any, fallback_type: Any) -> str:
        primary_normalized = str(primary_type or "").upper()
        fallback_normalized = str(fallback_type or "").upper()
        if fallback_normalized == "IMAGE" and primary_normalized != "IMAGE":
            return fallback_normalized
        if primary_normalized in {"", "STRING", "LIST"} and fallback_normalized:
            return fallback_normalized
        return primary_normalized or fallback_normalized or "STRING"


class WebappService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.repo = WebappRepository(db)
        self.mapper = ExtendedNodeMapper()

    @staticmethod
    def _node_info_payload(item: NodeField) -> dict[str, Any]:
        return {
            "nodeId": item.nodeId,
            "nodeName": item.nodeName,
            "fieldName": item.fieldName,
            "fieldValue": item.fieldValue,
            "fieldType": item.fieldType,
            "displayName": item.displayName or item.fieldName,
            "description": item.description,
            "fieldData": item.fieldData,
            "required": item.required,
            "editable": item.editable,
        }

    def _merged_node_info_list(
        self,
        workflow_json: dict[str, Any],
        stored_fields: list[Any],
        selected_only: bool = False,
    ) -> list[dict[str, Any]]:
        extracted_fields = self.mapper.extract_editable_fields(workflow_json)
        stored_field_map = {
            (str(item.nodeId), item.fieldName): {
                "nodeId": str(item.nodeId),
                "nodeName": item.nodeName,
                "fieldName": item.fieldName,
                "fieldValue": item.fieldValue,
                "fieldType": item.fieldType,
                "displayName": item.displayName or item.fieldName,
                "description": item.description,
                "fieldData": item.fieldData,
                "required": item.required,
                "editable": item.editable,
            }
            for item in stored_fields
            if item.nodeId and item.fieldName
        }
        node_info_list: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for item in extracted_fields:
            payload = self._node_info_payload(item)
            key = (payload["nodeId"], payload["fieldName"])
            stored_payload = stored_field_map.get(key)
            if stored_payload is not None:
                payload.update(stored_payload)
                payload["fieldType"] = self.mapper._preferred_field_type(
                    stored_payload.get("fieldType"),
                    item.fieldType,
                )
                payload["selected"] = True
            else:
                payload["selected"] = False
            node_info_list.append(payload)
            seen.add(key)
        for key, stored_payload in stored_field_map.items():
            if key in seen:
                continue
            node_info_list.append({**stored_payload, "selected": True})
        if selected_only:
            return [item for item in node_info_list if item.get("selected")]
        return node_info_list

    def _selected_fields_for_rebuild(self, webapp_id: str, extracted_fields: list[NodeField]) -> list[NodeField]:
        existing_rows = self.repo.list_editable_fields(webapp_id)
        if not existing_rows:
            return []
        extracted_field_map = {(item.nodeId, item.fieldName): item for item in extracted_fields}
        selected_fields: list[NodeField] = []
        for row in existing_rows:
            if not row.nodeId or not row.fieldName:
                continue
            extracted = extracted_field_map.get((str(row.nodeId), row.fieldName))
            if extracted is None:
                continue
            selected_fields.append(
                NodeField(
                    nodeId=extracted.nodeId,
                    nodeName=row.nodeName or extracted.nodeName,
                    fieldName=extracted.fieldName,
                    fieldValue=row.fieldValue,
                    fieldType=self.mapper._preferred_field_type(row.fieldType, extracted.fieldType),
                    displayName=row.displayName or extracted.displayName or extracted.fieldName,
                    description=row.description or extracted.description,
                    fieldData=row.fieldData if row.fieldData is not None else extracted.fieldData,
                    required=row.required,
                    editable=row.editable,
                )
            )
        return selected_fields

    def get_webapp(
        self,
        webapp_id: str,
        owner_user_id: str | None,
        allow_published: bool = False,
        selected_only: bool = False,
    ) -> dict:
        workflow = self.repo.get_accessible_workflow(
            webapp_id=webapp_id,
            owner_user_id=owner_user_id,
            allow_published=allow_published,
        )
        if workflow is None:
            raise AppError(code="RESOURCE_NOT_FOUND", message=f"webapp {webapp_id} not found", status_code=404)
        fields = self.repo.list_editable_fields(webapp_id)
        node_info_list = self._merged_node_info_list(workflow.workflow_json, fields, selected_only=selected_only)
        return {
            "webapp_id": webapp_id,
            "name": workflow.name,
            "description": workflow.description,
            "workflow_json": workflow.workflow_json,
            "tags": workflow.tags or [],
            "owner_user_id": workflow.owner_user_id,
            "owner_username": workflow.owner_username,
            "is_published": bool(workflow.is_published),
            "published_at": isoformat_utc8(workflow.published_at),
            "published_by_user_id": workflow.published_by_user_id,
            "published_by_username": workflow.published_by_username,
            "run_mode": workflow.run_mode,
            "created_at": isoformat_utc8(workflow.created_at),
            "updated_at": isoformat_utc8(workflow.updated_at),
            "nodeInfoList": node_info_list,
        }

    def _ensure_mutable_by_actor(self, workflow, actor_user_id: str | None) -> None:
        if workflow is None:
            return
        if actor_user_id is None:
            return
        if str(workflow.owner_user_id or "") != str(actor_user_id):
            raise AppError(code="AUTH_FORBIDDEN", message=f"webapp {workflow.webapp_id} forbidden", status_code=403)

    def rebuild_mapping(
        self,
        webapp_id: str,
        workflow_json: dict,
        created_by: str | None,
        owner_user_id: str | None,
        actor_user_id: str | None,
        owner_username: str | None,
        name: str | None = None,
        description: str | None = None,
        run_mode: str | None = None,
        tags: list[str] | None = None,
    ) -> dict:
        if not isinstance(workflow_json, dict) or not workflow_json:
            raise AppError(code="VALIDATION_ERROR", message="workflow_json invalid", status_code=400)
        current = self.repo.get_workflow(webapp_id)
        self._ensure_mutable_by_actor(current, actor_user_id)
        if current is not None and owner_user_id is not None and current.owner_user_id != owner_user_id:
            raise AppError(code="AUTH_FORBIDDEN", message=f"webapp {webapp_id} forbidden", status_code=403)
        extracted = self.mapper.extract_editable_fields(workflow_json)
        selected_fields = self._selected_fields_for_rebuild(webapp_id, extracted)
        self.repo.save_workflow_and_rebuild_fields(
            webapp_id=webapp_id,
            workflow_json=workflow_json,
            created_by=created_by,
            owner_user_id=owner_user_id,
            owner_username=owner_username,
            fields=selected_fields,
            name=name,
            description=description,
            run_mode=run_mode,
            tags=tags,
        )
        return {
            "webapp_id": webapp_id,
            "owner_user_id": owner_user_id,
            "owner_username": owner_username,
            "editable_field_count": len(extracted),
        }

    def create_webapp(
        self,
        name: str,
        workflow_json: dict,
        created_by: str | None,
        owner_user_id: str,
        owner_username: str | None,
        webapp_id: str | None = None,
        run_mode: str | None = None,
        tags: list[str] | None = None,
    ) -> dict:
        normalized_name = (name or "").strip()
        if not normalized_name:
            raise AppError(code="VALIDATION_ERROR", message="name invalid", status_code=400)
        candidate = (webapp_id or "").strip()
        if not candidate:
            slug = re.sub(r"[^a-z0-9]+", "-", normalized_name.lower()).strip("-")
            if not slug:
                slug = "webapp"
            base = f"wa-{slug}"
            candidate = base
            index = 2
            while self.repo.get_workflow(candidate) is not None:
                candidate = f"{base}-{index}"
                index += 1
        return self.rebuild_mapping(
            candidate,
            workflow_json,
            created_by,
            owner_user_id=owner_user_id,
            actor_user_id=owner_user_id,
            owner_username=owner_username,
            name=name,
            run_mode=run_mode,
            tags=tags,
        )

    def update_webapp(
        self,
        webapp_id: str,
        owner_user_id: str | None,
        actor_user_id: str | None,
        name: str | None = None,
        description: str | None = None,
        workflow_json: dict | None = None,
        run_mode: str | None = None,
        tags: list[str] | None = None,
        node_info_list: list[dict] | None = None,
    ) -> dict:
        workflow = self.repo.get_workflow(webapp_id, owner_user_id=owner_user_id)
        if workflow is None:
            raise AppError(code="RESOURCE_NOT_FOUND", message=f"webapp {webapp_id} not found", status_code=404)
        self._ensure_mutable_by_actor(workflow, actor_user_id)

        if workflow_json is not None:
            return self.rebuild_mapping(
                webapp_id=webapp_id,
                workflow_json=workflow_json,
                created_by=owner_user_id,
                owner_user_id=owner_user_id or workflow.owner_user_id,
                actor_user_id=actor_user_id,
                owner_username=workflow.owner_username,
                name=name or workflow.name,
                description=description or workflow.description,
                run_mode=run_mode or workflow.run_mode,
                tags=tags if tags is not None else workflow.tags,
            )

        if name is not None:
            workflow.name = name
        if description is not None:
            workflow.description = description
        if run_mode is not None:
            workflow.run_mode = run_mode
        if tags is not None:
            workflow.tags = tags

        if node_info_list is not None:
            self.repo.update_editable_fields(webapp_id, node_info_list)

        workflow.updated_at = now_utc()
        self.db.add(workflow)
        self.db.commit()
        self.db.refresh(workflow)

        return self.get_webapp(webapp_id, owner_user_id)

    def list_webapps(
        self,
        owner_user_id: str | None,
        keyword: str | None,
        page: int,
        page_size: int,
        published_only: bool = False,
    ) -> dict:
        rows, total = self.repo.list_workflows(
            owner_user_id=owner_user_id,
            keyword=keyword,
            page=page,
            page_size=page_size,
            published_only=published_only,
        )
        items = [
            {
                "webapp_id": row.webapp_id,
                "name": row.name,
                "description": row.description,
                "tags": row.tags or [],
                "owner_user_id": row.owner_user_id,
                "owner_username": row.owner_username,
                "created_by": row.created_by,
                "is_published": bool(row.is_published),
                "published_at": isoformat_utc8(row.published_at),
                "published_by_user_id": row.published_by_user_id,
                "published_by_username": row.published_by_username,
                "run_mode": row.run_mode,
                "updated_at": isoformat_utc8(row.updated_at),
            }
            for row in rows
        ]
        return {"page": page, "page_size": page_size, "total": total, "items": items}

    def publish_webapp(
        self,
        webapp_id: str,
        owner_user_id: str | None,
        actor_user_id: str | None,
        owner_username: str | None,
        is_published: bool,
    ) -> dict:
        current = self.repo.get_workflow(webapp_id)
        if current is None:
            raise AppError(code="RESOURCE_NOT_FOUND", message=f"webapp {webapp_id} not found", status_code=404)
        self._ensure_mutable_by_actor(current, actor_user_id)
        workflow = self.repo.set_publish_status(
            webapp_id=webapp_id,
            owner_user_id=owner_user_id,
            is_published=is_published,
            published_by_user_id=owner_user_id,
            published_by_username=owner_username,
        )
        if workflow is None:
            raise AppError(code="RESOURCE_NOT_FOUND", message=f"webapp {webapp_id} not found", status_code=404)
        return {
            "webapp_id": workflow.webapp_id,
            "is_published": bool(workflow.is_published),
            "published_at": isoformat_utc8(workflow.published_at),
            "published_by_user_id": workflow.published_by_user_id,
            "published_by_username": workflow.published_by_username,
        }

    def delete_webapps(self, webapp_ids: list[str], owner_user_id: str | None, actor_user_id: str | None) -> dict:
        for workflow in self.repo.list_workflows_by_webapp_ids(webapp_ids):
            self._ensure_mutable_by_actor(workflow, actor_user_id)
        deleted = self.repo.delete_workflows_by_webapp_ids(webapp_ids=webapp_ids, owner_user_id=owner_user_id)
        return {"requested": len(webapp_ids), "deleted": deleted}

    def workflow_to_api_format(self, workflow_json: dict) -> dict:
        return self.mapper.workflow_to_api_format(workflow_json)

    def apply_field_changes(self, workflow_json: dict, node_info_list: list[dict]) -> dict:
        node_fields = [NodeField.from_dict(item) for item in node_info_list]
        return self.mapper.apply_field_changes(workflow_json, node_fields)
