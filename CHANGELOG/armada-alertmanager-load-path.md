# armada/alertmanager-load-path

## Changed
- Loading an alertmanager config by name now stays inside `/alertmanager`.
- The metric counts response is sent as `application/json`.

Replaces the still-needed parts of #57. The admin password display is left as it is.
