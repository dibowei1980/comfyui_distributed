from pathlib import PurePath

from master.app.services.workflow_editable_extractor import EditableNodeField, WorkflowEditableExtractor


class WorkflowWidgetValueAccessor:
    def read_default(self, node: dict, input_name: str) -> str | int | float | bool | None:
        inputs = node.get("inputs")
        if isinstance(inputs, dict):
            value = inputs.get(input_name)
            if isinstance(value, (str, int, float, bool)):
                return value
        widgets_values = node.get("widgets_values")
        if isinstance(widgets_values, dict):
            value = widgets_values.get(input_name)
            if isinstance(value, (str, int, float, bool)):
                return value
        if isinstance(widgets_values, list):
            for value in widgets_values:
                if isinstance(value, (str, int, float, bool)):
                    return value
        return None

    def write_value(self, node: dict, input_name: str, field_value: str | int | float | bool) -> None:
        inputs = node.get("inputs")
        if isinstance(inputs, dict) and input_name in inputs:
            inputs[input_name] = field_value
            return
        widgets_values = node.get("widgets_values")
        if isinstance(widgets_values, dict):
            widgets_values[input_name] = field_value
            return
        if isinstance(widgets_values, list):
            if widgets_values:
                widgets_values[0] = field_value
            else:
                widgets_values.append(field_value)
            return
        node["widgets_values"] = {input_name: field_value}


class WorkflowOverrideApplier:
    def __init__(self, value_accessor: WorkflowWidgetValueAccessor | None = None) -> None:
        self.value_accessor = value_accessor or WorkflowWidgetValueAccessor()

    def apply_node_info_list(self, workflow_json: dict, node_info_list: list[dict]) -> dict:
        node_map = {str(node.get("id")): node for node in workflow_json.get("nodes", []) if node.get("id") is not None}
        for item in node_info_list:
            node_id = item.get("nodeId")
            field_name = item.get("fieldName")
            field_type = item.get("fieldType")
            field_value = item.get("fieldValue")
            if not field_name or not field_type:
                raise ValueError("fieldName/fieldType 缺失")
            node = node_map.get(str(node_id))
            if node is None:
                raise ValueError(f"node not found: {node_id}")
            if field_type == "COMBO":
                enum_options = item.get("fieldData")
                if isinstance(enum_options, list) and field_value not in enum_options:
                    raise ValueError(f"COMBO 值非法: {field_value}")
            if not isinstance(field_value, (str, int, float, bool)):
                raise ValueError(f"fieldValue 类型不支持: {type(field_value).__name__}")
            self.value_accessor.write_value(node, str(field_name), field_value)
        return workflow_json

    def apply_with_node_errors(self, workflow_json: dict, node_info_list: list[dict]) -> tuple[dict, dict[str, dict]]:
        node_errors: dict[str, dict] = {}
        node_map = {str(node.get("id")): node for node in workflow_json.get("nodes", []) if node.get("id") is not None}
        for item in node_info_list:
            node_id = str(item.get("nodeId", ""))
            field_name = str(item.get("fieldName", ""))
            key = f"{node_id}:{field_name}" if node_id or field_name else "unknown"
            try:
                field_type = item.get("fieldType")
                field_value = item.get("fieldValue")
                if not field_name or not field_type:
                    raise ValueError("fieldName/fieldType 缺失")
                node = node_map.get(node_id)
                if node is None:
                    raise ValueError(f"node not found: {node_id}")
                if field_type == "COMBO":
                    enum_options = item.get("fieldData")
                    if isinstance(enum_options, list) and field_value not in enum_options:
                        raise ValueError(f"COMBO 值非法: {field_value}")
                if field_type == "IMAGE" and isinstance(field_value, str):
                    pure = PurePath(field_value)
                    if pure.name != field_value or ".." in pure.parts:
                        raise ValueError("IMAGE 文件名非法")
                if not isinstance(field_value, (str, int, float, bool)):
                    raise ValueError(f"fieldValue 类型不支持: {type(field_value).__name__}")
                self.value_accessor.write_value(node, field_name, field_value)
            except Exception as exc:
                node_errors[key] = {"error_code": "NODE_TYPE_MISMATCH", "message": str(exc)}
        return workflow_json, node_errors


class WebappMappingRebuilder:
    def __init__(self, extractor: WorkflowEditableExtractor | None = None) -> None:
        self.extractor = extractor or WorkflowEditableExtractor()
        self._fields_by_key: dict[tuple[str, str, str], EditableNodeField] = {}

    def rebuild(self, webapp_id: str, workflow_json: dict) -> int:
        extracted = self.extractor.extract_single_input_fields({"webapp_id": webapp_id, **workflow_json})
        self._fields_by_key = {}
        for item in extracted:
            node_id = item.nodeId
            if node_id is None:
                continue
            self._fields_by_key[(webapp_id, node_id, item.fieldName)] = item
        return len(self._fields_by_key)
