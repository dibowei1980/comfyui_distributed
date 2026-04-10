from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from master.app.models.entities import WebappEditableField, WebappWorkflow
from master.app.webapp_core.models import NodeField
from shared.timezone import now_utc


class WebappRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get_workflow(self, webapp_id: str, owner_user_id: str | None = None) -> WebappWorkflow | None:
        stmt = select(WebappWorkflow).where(WebappWorkflow.webapp_id == webapp_id)
        if owner_user_id is not None:
            stmt = stmt.where(WebappWorkflow.owner_user_id == owner_user_id)
        return self.db.scalar(stmt)

    def get_accessible_workflow(
        self,
        webapp_id: str,
        owner_user_id: str | None,
        allow_published: bool,
    ) -> WebappWorkflow | None:
        stmt = select(WebappWorkflow).where(WebappWorkflow.webapp_id == webapp_id)
        if owner_user_id is not None:
            if allow_published:
                stmt = stmt.where(
                    or_(
                        WebappWorkflow.owner_user_id == owner_user_id,
                        WebappWorkflow.is_published.is_(True),
                    )
                )
            else:
                stmt = stmt.where(WebappWorkflow.owner_user_id == owner_user_id)
        return self.db.scalar(stmt)

    def list_workflows(
        self,
        owner_user_id: str | None,
        keyword: str | None,
        page: int,
        page_size: int,
        published_only: bool = False,
    ) -> tuple[list[WebappWorkflow], int]:
        stmt = select(WebappWorkflow)
        count_stmt = select(func.count(WebappWorkflow.id))
        if published_only:
            stmt = stmt.where(WebappWorkflow.is_published.is_(True))
            count_stmt = count_stmt.where(WebappWorkflow.is_published.is_(True))
        elif owner_user_id is not None:
            stmt = stmt.where(WebappWorkflow.owner_user_id == owner_user_id)
            count_stmt = count_stmt.where(WebappWorkflow.owner_user_id == owner_user_id)
        if keyword:
            like_value = f"%{keyword}%"
            stmt = stmt.where(WebappWorkflow.webapp_id.ilike(like_value))
            count_stmt = count_stmt.where(WebappWorkflow.webapp_id.ilike(like_value))
        stmt = stmt.order_by(WebappWorkflow.updated_at.desc(), WebappWorkflow.id.desc())
        stmt = stmt.offset((page - 1) * page_size).limit(page_size)
        return list(self.db.scalars(stmt)), int(self.db.scalar(count_stmt) or 0)

    def list_workflows_by_webapp_ids(self, webapp_ids: list[str]) -> list[WebappWorkflow]:
        if not webapp_ids:
            return []
        stmt = select(WebappWorkflow).where(WebappWorkflow.webapp_id.in_(webapp_ids))
        return list(self.db.scalars(stmt))

    def list_editable_fields(self, webapp_id: str) -> list[WebappEditableField]:
        stmt = (
            select(WebappEditableField)
            .where(WebappEditableField.webapp_id == webapp_id)
            .order_by(WebappEditableField.nodeId.asc(), WebappEditableField.fieldName.asc())
        )
        return list(self.db.scalars(stmt))

    def save_workflow_and_rebuild_fields(
        self,
        webapp_id: str,
        workflow_json: dict,
        created_by: str | None,
        owner_user_id: str,
        owner_username: str | None,
        fields: list[NodeField],
        name: str | None = None,
        description: str | None = None,
        run_mode: str | None = None,
        tags: list[str] | None = None,
    ) -> int:
        current = self.get_workflow(webapp_id)
        timestamp = now_utc()
        if current is None:
            current = WebappWorkflow(
                id=self._next_id(WebappWorkflow),
                webapp_id=webapp_id,
                name=name,
                description=description,
                workflow_json=workflow_json,
                tags=tags or [],
                created_by=created_by,
                owner_user_id=owner_user_id,
                owner_username=owner_username,
                run_mode=run_mode or "8g",
                created_at=timestamp,
                updated_at=timestamp,
            )
            self.db.add(current)
            self.db.flush()
        else:
            current.workflow_json = workflow_json
            current.created_by = created_by
            current.owner_user_id = owner_user_id
            current.owner_username = owner_username
            if name is not None:
                current.name = name
            if description is not None:
                current.description = description
            if run_mode is not None:
                current.run_mode = run_mode
            if tags is not None:
                current.tags = tags
            current.updated_at = timestamp
            self.db.add(current)
            self.db.flush()
        self.db.execute(delete(WebappEditableField).where(WebappEditableField.webapp_id == webapp_id))
        rows: list[WebappEditableField] = []
        next_field_id = self._next_id(WebappEditableField)
        for item in fields:
            rows.append(
                WebappEditableField(
                    id=next_field_id,
                    webapp_id=webapp_id,
                    nodeId=item.nodeId,
                    nodeName=item.nodeName,
                    fieldName=item.fieldName,
                    fieldType=item.fieldType,
                    fieldValue=self._serialize_field_value(item.fieldValue),
                    displayName=item.displayName,
                    description=item.description,
                    fieldData=item.fieldData,
                    required=item.required,
                    editable=item.editable,
                )
            )
            next_field_id += 1
        if rows:
            self.db.add_all(rows)
        self.db.commit()
        return len(rows)

    def update_editable_fields(self, webapp_id: str, node_info_list: list[dict]) -> int:
        existing_rows = {
            (str(row.nodeId), row.fieldName): row
            for row in self.list_editable_fields(webapp_id)
            if row.nodeId and row.fieldName
        }
        incoming_keys: set[tuple[str, str]] = set()
        next_field_id = self._next_id(WebappEditableField)
        updated_count = 0
        for node_info in node_info_list:
            node_id = node_info.get("nodeId")
            field_name = node_info.get("fieldName")
            if not node_id or not field_name:
                continue

            key = (str(node_id), field_name)
            incoming_keys.add(key)
            row = existing_rows.get(key)
            if row is not None:
                row.nodeName = node_info.get("nodeName") or row.nodeName
                row.fieldType = node_info.get("fieldType") or row.fieldType
                row.fieldValue = self._serialize_field_value(node_info.get("fieldValue"))
                row.displayName = node_info.get("displayName") or field_name
                row.description = node_info.get("description") or ""
                row.fieldData = node_info.get("fieldData")
                if node_info.get("required") is not None:
                    row.required = bool(node_info.get("required"))
                if node_info.get("editable") is not None:
                    row.editable = bool(node_info.get("editable"))
                updated_count += 1
                continue

            self.db.add(
                WebappEditableField(
                    id=next_field_id,
                    webapp_id=webapp_id,
                    nodeId=str(node_id),
                    nodeName=node_info.get("nodeName"),
                    fieldName=field_name,
                    fieldType=node_info.get("fieldType") or "STRING",
                    fieldValue=self._serialize_field_value(node_info.get("fieldValue")),
                    displayName=node_info.get("displayName") or field_name,
                    description=node_info.get("description") or "",
                    fieldData=node_info.get("fieldData"),
                    required=bool(node_info.get("required")) if node_info.get("required") is not None else False,
                    editable=bool(node_info.get("editable")) if node_info.get("editable") is not None else True,
                )
            )
            next_field_id += 1
            updated_count += 1

        rows_to_delete = [row.id for key, row in existing_rows.items() if key not in incoming_keys]
        if rows_to_delete:
            self.db.execute(
                delete(WebappEditableField).where(WebappEditableField.id.in_(rows_to_delete))
            )
        self.db.commit()
        return updated_count

    def _serialize_field_value(self, value) -> str | None:
        if value is None:
            return None
        if isinstance(value, (str, int, float, bool)):
            return str(value)
        if isinstance(value, (list, dict)):
            import json
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    def set_publish_status(
        self,
        webapp_id: str,
        owner_user_id: str | None,
        is_published: bool,
        published_by_user_id: str | None,
        published_by_username: str | None,
    ) -> WebappWorkflow | None:
        workflow = self.get_workflow(webapp_id=webapp_id, owner_user_id=owner_user_id)
        if workflow is None:
            return None
        workflow.is_published = is_published
        workflow.published_at = now_utc() if is_published else None
        workflow.published_by_user_id = published_by_user_id if is_published else None
        workflow.published_by_username = published_by_username if is_published else None
        workflow.updated_at = now_utc()
        self.db.add(workflow)
        self.db.commit()
        self.db.refresh(workflow)
        return workflow

    def delete_workflows_by_webapp_ids(self, webapp_ids: list[str], owner_user_id: str | None) -> int:
        if not webapp_ids:
            return 0
        query = select(WebappWorkflow.webapp_id).where(WebappWorkflow.webapp_id.in_(webapp_ids))
        if owner_user_id is not None:
            query = query.where(WebappWorkflow.owner_user_id == owner_user_id)
        target_ids = list(self.db.scalars(query))
        if not target_ids:
            return 0
        self.db.execute(delete(WebappEditableField).where(WebappEditableField.webapp_id.in_(target_ids)))
        result = self.db.execute(delete(WebappWorkflow).where(WebappWorkflow.webapp_id.in_(target_ids)))
        self.db.commit()
        return int(result.rowcount or 0)

    def _next_id(self, model: type[WebappWorkflow] | type[WebappEditableField]) -> int:
        current_max = self.db.scalar(select(func.max(model.id)))
        if current_max is None:
            return 1
        return int(current_max) + 1
