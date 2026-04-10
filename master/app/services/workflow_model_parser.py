class WorkflowModelParser:
    def parse_required_models(self, workflow_json: dict) -> list[str]:
        models = workflow_json.get("required_models")
        if isinstance(models, list):
            return [str(item) for item in models]
        return []
