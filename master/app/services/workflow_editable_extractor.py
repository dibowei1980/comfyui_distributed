import json
from dataclasses import dataclass
from typing import Any


@dataclass
class EditableNodeField:
    webapp_id: str
    nodeId: str
    nodeName: str
    fieldName: str
    fieldValue: str | int | float | bool | None
    fieldType: str
    displayName: str
    description: str | None
    fieldData: list | None
    required: bool
    editable: bool


FIELD_TYPE_MAP = {
    "STRING": "STRING",
    "STRING_": "STRING",
    "TEXT": "STRING",
    "INT": "INT",
    "FLOAT": "FLOAT",
    "BOOLEAN": "BOOLEAN",
    "IMAGE": "IMAGE",
    "LATENT": "IMAGE",
    "AUDIO": "AUDIO",
    "VIDEO": "VIDEO",
}

EXCLUDED_NODE_TYPES = {
    "KSampler",
    "KSamplerAdvanced",
    "SamplerCustom",
    "SamplerCustomAdvanced",
    "VAEDecode",
    "VAEEncode",
    "VAEDecodeTiled",
    "VAEEncodeTiled",
    "EmptyLatentImage",
    "EmptyLatentImageCustomSize",
    "SaveImage",
    "PreviewImage",
}

CONNECTION_TYPES = {
    "MODEL",
    "CONDITIONING",
    "LATENT",
    "IMAGE",
    "MASK",
    "VAE",
    "CLIP",
    "CONTROL_NET",
}

NODE_INPUT_DEFINITIONS: dict[str, list[dict]] = {
    "CheckpointLoaderSimple": [
        {"name": "ckpt_name", "type": "COMBO", "displayName": "Checkpoint", "description": "Select the checkpoint to load"},
    ],
    "CLIPTextEncode": [
        {"name": "text", "type": "STRING", "displayName": "Text", "description": "The text to encode"},
    ],
    "CLIPTextEncodeSDXL": [
        {"name": "text_g", "type": "STRING", "displayName": "Text G", "description": "The text to encode (G)"},
        {"name": "text_l", "type": "STRING", "displayName": "Text L", "description": "The text to encode (L)"},
    ],
    "LoadImage": [
        {"name": "image", "type": "IMAGE", "displayName": "Image", "description": "The input image"},
    ],
    "LoraLoader": [
        {"name": "lora_name", "type": "COMBO", "displayName": "Lora", "description": "Select the LoRA to load"},
        {"name": "strength_model", "type": "FLOAT", "displayName": "Model Strength", "description": "LoRA strength for model"},
        {"name": "strength_clip", "type": "FLOAT", "displayName": "Clip Strength", "description": "LoRA strength for clip"},
    ],
    "LoraLoaderModelOnly": [
        {"name": "lora_name", "type": "COMBO", "displayName": "Lora", "description": "Select the LoRA to load"},
        {"name": "strength_model", "type": "FLOAT", "displayName": "Model Strength", "description": "LoRA strength for model"},
    ],
    "ControlNetLoader": [
        {"name": "control_net_name", "type": "COMBO", "displayName": "ControlNet", "description": "Select the ControlNet to load"},
    ],
    "DiffControlNetLoader": [
        {"name": "control_net_name", "type": "COMBO", "displayName": "ControlNet", "description": "Select the ControlNet to load"},
    ],
    "StyleModelLoader": [
        {"name": "style_model_name", "type": "COMBO", "displayName": "Style Model", "description": "Select the style model to load"},
    ],
    "CLIPVisionLoader": [
        {"name": "clip_name", "type": "COMBO", "displayName": "CLIP Vision", "description": "Select the CLIP Vision model to load"},
    ],
    "UNETLoader": [
        {"name": "unet_name", "type": "COMBO", "displayName": "UNET", "description": "Select the UNET to load"},
    ],
    "CLIPLoader": [
        {"name": "clip_name", "type": "COMBO", "displayName": "CLIP", "description": "Select the CLIP to load"},
    ],
    "VAELoader": [
        {"name": "vae_name", "type": "COMBO", "displayName": "VAE", "description": "Select the VAE to load"},
    ],
    "UpscaleModelLoader": [
        {"name": "model_name", "type": "COMBO", "displayName": "Upscale Model", "description": "Select the upscale model to load"},
    ],
    "GLIGENLoader": [
        {"name": "gligen_name", "type": "COMBO", "displayName": "GLIGEN", "description": "Select the GLIGEN model to load"},
    ],
    "HypernetworkLoader": [
        {"name": "hypernetwork_name", "type": "COMBO", "displayName": "Hypernetwork", "description": "Select the hypernetwork to load"},
        {"name": "strength", "type": "FLOAT", "displayName": "Strength", "description": "Hypernetwork strength"},
    ],
    "FreeU_V2": [
        {"name": "b1", "type": "FLOAT", "displayName": "B1", "description": "First stage backbone scale factor"},
        {"name": "b2", "type": "FLOAT", "displayName": "B2", "description": "Second stage backbone scale factor"},
        {"name": "s1", "type": "FLOAT", "displayName": "S1", "description": "First stage skip scale factor"},
        {"name": "s2", "type": "FLOAT", "displayName": "S2", "description": "Second stage skip scale factor"},
    ],
    "BasicScheduler": [
        {"name": "scheduler", "type": "COMBO", "displayName": "Scheduler", "description": "Select the scheduler"},
        {"name": "steps", "type": "INT", "displayName": "Steps", "description": "Number of steps"},
    ],
    "KSamplerSelect": [
        {"name": "sampler_name", "type": "COMBO", "displayName": "Sampler", "description": "Select the sampler"},
    ],
    "SamplerCustom": [
        {"name": "add_noise", "type": "BOOLEAN", "displayName": "Add Noise", "description": "Whether to add noise"},
        {"name": "noise_seed", "type": "INT", "displayName": "Seed", "description": "Random seed"},
    ],
    "EmptyLatentImage": [
        {"name": "width", "type": "INT", "displayName": "Width", "description": "Image width"},
        {"name": "height", "type": "INT", "displayName": "Height", "description": "Image height"},
        {"name": "batch_size", "type": "INT", "displayName": "Batch Size", "description": "Batch size"},
    ],
    "LoadImageMask": [
        {"name": "image", "type": "IMAGE", "displayName": "Image", "description": "The input image for mask"},
        {"name": "channel", "type": "COMBO", "displayName": "Channel", "description": "Color channel to use"},
    ],
}


class WorkflowEditableExtractor:
    def extract_editable_fields(self, workflow_json: dict, webapp_id: str = "unknown") -> list[EditableNodeField]:
        if not workflow_json or "nodes" not in workflow_json:
            return []

        fields: list[EditableNodeField] = []
        nodes = workflow_json.get("nodes", [])
        nodes = sorted(nodes, key=lambda n: n.get("id", 0))

        links = workflow_json.get("links", [])
        link_map = {link[0]: link for link in links if isinstance(link, list) and len(link) >= 5}

        for node in nodes:
            node_id = str(node.get("id", ""))
            node_type = node.get("type", "")

            if not node_type or node_type in EXCLUDED_NODE_TYPES:
                continue

            node_inputs = node.get("inputs", [])
            linked_input_names = set()
            for inp in node_inputs:
                if inp.get("link") is not None:
                    inp_name = inp.get("name", "")
                    if inp_name:
                        linked_input_names.add(inp_name)

            widgets_values = node.get("widgets_values", [])
            input_defs = NODE_INPUT_DEFINITIONS.get(node_type, [])

            if input_defs:
                widget_idx = 0
                for field_def in input_defs:
                    field_name = field_def["name"]
                    if field_name in linked_input_names:
                        widget_idx += 1
                        continue

                    field_type = field_def.get("type", "STRING")
                    display_name = field_def.get("displayName", field_name)
                    description = field_def.get("description", "")

                    field_value = None
                    if widget_idx < len(widgets_values):
                        field_value = widgets_values[widget_idx]

                    mapped_type = self._map_field_type(field_type)

                    fields.append(
                        EditableNodeField(
                            webapp_id=webapp_id,
                            nodeId=node_id,
                            nodeName=node_type,
                            fieldName=field_name,
                            fieldValue=self._serialize_value(field_value),
                            fieldType=mapped_type,
                            displayName=display_name,
                            description=description,
                            fieldData=None,
                            required=True,
                            editable=True,
                        )
                    )
                    widget_idx += 1
            else:
                for idx, value in enumerate(widgets_values):
                    if value is None:
                        continue
                    if isinstance(value, (list, dict)):
                        continue

                    field_name = f"widget_{idx}"
                    field_type = self._infer_type(value)
                    display_name = f"Widget {idx + 1}"
                    description = f"Widget value at index {idx}"

                    fields.append(
                        EditableNodeField(
                            webapp_id=webapp_id,
                            nodeId=node_id,
                            nodeName=node_type,
                            fieldName=field_name,
                            fieldValue=self._serialize_value(value),
                            fieldType=field_type,
                            displayName=display_name,
                            description=description,
                            fieldData=None,
                            required=False,
                            editable=True,
                        )
                    )

        return fields

    def _map_field_type(self, raw_type: str) -> str:
        if raw_type in FIELD_TYPE_MAP:
            return FIELD_TYPE_MAP[raw_type]
        if raw_type in ("COMBO", "COMBO_"):
            return "LIST"
        if raw_type.startswith("FLOAT"):
            return "FLOAT"
        if raw_type.startswith("INT"):
            return "INT"
        return "STRING"

    def _infer_type(self, value: Any) -> str:
        if isinstance(value, bool):
            return "BOOLEAN"
        if isinstance(value, int):
            return "INT"
        if isinstance(value, float):
            return "FLOAT"
        if isinstance(value, str):
            if any(ext in value.lower() for ext in [".png", ".jpg", ".jpeg", ".webp", ".gif"]):
                return "IMAGE"
            if any(ext in value.lower() for ext in [".mp3", ".wav", ".ogg", ".flac"]):
                return "AUDIO"
            if any(ext in value.lower() for ext in [".mp4", ".webm", ".avi", ".mov"]):
                return "VIDEO"
            return "STRING"
        return "STRING"

    def _serialize_value(self, value: Any) -> str | int | float | bool | None:
        if value is None:
            return None
        if isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, (list, dict)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    def apply_field_changes(self, workflow_json: dict, field_changes: list[dict]) -> dict:
        if not workflow_json or "nodes" not in workflow_json:
            return workflow_json

        workflow = json.loads(json.dumps(workflow_json))

        field_map = {}
        for change in field_changes:
            node_id = str(change.get("nodeId", ""))
            field_name = str(change.get("fieldName", ""))
            key = f"{node_id}_{field_name}"
            field_map[key] = change

        for node in workflow.get("nodes", []):
            node_id = str(node.get("id", ""))
            node_type = node.get("type", "")

            input_defs = NODE_INPUT_DEFINITIONS.get(node_type, [])
            widgets_values = list(node.get("widgets_values", []))

            if input_defs:
                widget_idx = 0
                for field_def in input_defs:
                    field_name = field_def["name"]
                    key = f"{node_id}_{field_name}"

                    if key in field_map:
                        new_value = field_map[key].get("fieldValue")
                        if widget_idx < len(widgets_values):
                            widgets_values[widget_idx] = new_value
                        else:
                            while len(widgets_values) < widget_idx:
                                widgets_values.append(None)
                            widgets_values.append(new_value)

                    widget_idx += 1
            else:
                for idx in range(len(widgets_values)):
                    key = f"{node_id}_widget_{idx}"
                    if key in field_map:
                        widgets_values[idx] = field_map[key].get("fieldValue")

            node["widgets_values"] = widgets_values

        return workflow

    def workflow_to_api_format(self, workflow_json: dict) -> dict:
        if not workflow_json or "nodes" not in workflow_json:
            return {}

        api_format = {}
        links = workflow_json.get("links", [])
        link_map = {link[0]: link for link in links if isinstance(link, list) and len(link) >= 5}

        for node in workflow_json.get("nodes", []):
            node_id = str(node.get("id", ""))
            node_type = node.get("type", "")

            if not node_type:
                continue

            inputs = {}

            node_inputs = node.get("inputs", [])
            for inp in node_inputs:
                inp_name = inp.get("name", "")
                link_id = inp.get("link")
                if link_id is not None and link_id in link_map:
                    link_info = link_map[link_id]
                    source_node_id = str(link_info[1])
                    source_output_idx = link_info[2]
                    inputs[inp_name] = [source_node_id, source_output_idx]

            widgets_values = node.get("widgets_values", [])
            input_defs = NODE_INPUT_DEFINITIONS.get(node_type, [])

            if input_defs:
                widget_idx = 0
                for field_def in input_defs:
                    field_name = field_def["name"]
                    if field_name in inputs:
                        widget_idx += 1
                        continue
                    if widget_idx < len(widgets_values):
                        inputs[field_name] = widgets_values[widget_idx]
                    widget_idx += 1
            else:
                for idx, val in enumerate(widgets_values):
                    if f"widget_{idx}" not in inputs:
                        inputs[f"widget_{idx}"] = val

            api_format[node_id] = {
                "inputs": inputs,
                "class_type": node_type,
                "_meta": {"title": node.get("title", node_type)},
            }

        return api_format
