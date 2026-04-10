class WebappWorkflowStore:
    def __init__(self) -> None:
        self._workflows: dict[str, dict] = {}

    def save_embedded_workflow(self, webapp_id: str, workflow_json: dict) -> None:
        self._workflows[webapp_id] = workflow_json

    def get_workflow(self, webapp_id: str) -> dict:
        workflow = self._workflows.get(webapp_id)
        if workflow is None:
            raise KeyError(f"workflow not found: {webapp_id}")
        return workflow
