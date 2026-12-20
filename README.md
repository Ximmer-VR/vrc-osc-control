# VRChat OSC Control

A Windows desktop app for selecting VRChat avatar OSC parameters, assigning shared names, and letting remote users control them through a website.

## Requirements

- Windows with Python 3.10 or newer and Tkinter
- VRChat running with OSC enabled
- Network access to `osccontrol.app` to create a share session

## Run From Source

In PowerShell from the project folder:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python .\src\main.py
```

The app uses `resource/icon.ico` for its window icon.

To create a share session automatically once VRChat responds and an avatar with
saved shared parameters loads, launch with `--auto-connect`:

```powershell
python .\src\main.py --auto-connect
```

The same flag works with the built executable. Auto-connect attempts registration
once per launch; ending a session does not automatically start another one.

The interface follows the Windows light/dark appearance setting and updates while the app is running. The theme preference is detected automatically; no settings-file changes are needed.

The entry point is `src/main.py`, and `OscControlApp` lives in
`src/osc_control_app.py`. OSC services, parameter management, and websocket
sessions live in `src/osc_services.py`, `src/parameter_management.py`, and
`src/control_session.py` respectively. `OscControlApp` coordinates the services
and handles UI callbacks. Protocol helpers remain in `src/osc_core.py`.
The OSC services own discovery, OSCQuery reads, the UDP listener, and the
advertised OSC/OSCQuery endpoints. The app coordinates their callbacks.
`ParameterManager` owns the active avatar, saved and discovered parameters,
value cache, persistence, and parameter remapping. `Settings` in
`src/settings.py` manages the shared settings file. `ControlSession` owns the
session lifecycle, queue, connection state, websocket worker, and protocol
handling. It reports remote changes through a callback; `OscSender` sends them
to VRChat.

## Tests

Install the development dependencies and run the test suite:

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest
```

Existing unittest-style tests are collected by pytest.

## VRChat Connection

The app discovers VRChat's `_oscjson._tcp.local.` OSCQuery service with Zeroconf. It uses the advertised host and TCP port for OSCQuery, and uses the advertised `OSC_IP` and `OSC_PORT` properties for outgoing OSC when available. By default, VRChat receives OSC on UDP `9000`. The app listens for VRChat OSC on an OS-assigned UDP port and advertises that port through `_osc._udp.local.` and its OSCQuery `HOST_INFO`, so it doesn't contend for the common `9001` receive port.

Avatar parameter definitions and initial values are read from OSCQuery. The app also listens for `/avatar/change` and OSC updates for selected shared parameters. It queries OSCQuery for the current avatar ID and falls back to the most recent `/avatar/change` event when necessary. Parameters can be added manually if discovery is unavailable. In the Shared parameters list, select an entry and use Move up or Move down to reorder it; the order is saved per avatar and synchronized to an active session.

Select a shared parameter to edit its path, name, type, category, and options in
the Avatar parameters section. Choose Update to save and synchronize the changes,
or Cancel edit to return to adding parameters.

When adding a shared parameter, optionally select or type a category. Newly entered
categories are saved in settings for reuse across avatars and app restarts. Leave
the category blank for an uncategorized parameter.

On first launch, the app creates `%LOCALAPPDATA%\VRChatOSCControl\settings.json` with defaults. Edit that file to configure connection and logging settings. OSCQuery and outgoing OSC overrides default to `null`, which lets Zeroconf discovery supply connection information. The receive listener defaults to `127.0.0.1` and `osc_receive_port: 0`; port `0` asks the OS for an available UDP port, which the app advertises to VRChat. Set a nonzero `osc_receive_port` to use a fixed port. The old default of `9001` is migrated to `0`.

Settings include `oscquery_url`, `osc_send_host`, `osc_send_port`, `osc_receive_host`, `osc_receive_port`, `api_websocket_url`, `supporter_key`, `connection_retries`, `connection_retry_delay`, `control_url_template`, `log_level`, and `log_file`. The optional `exclude` setting is a list of OSC parameter paths to hide from the Avatar parameters browser. Use `*` to match any sequence of characters, for example `["/avatar/parameters/AFK", "/avatar/parameters/FT/*"]`. Exclusions only affect the browser list; they do not remove parameters from an existing shared-parameter set.

Enter the optional `supporter_key` in the Control session area; it is saved to settings when you connect and included in the `register` message when nonempty. An optional password can be entered with the key; it is sent only with a nonempty supporter key and is not saved to settings. Leave `oscquery_url`, `osc_send_host`, and `osc_send_port` as `null` to use discovered values and localhost fallbacks. The default websocket and share-link URLs point to `osccontrol.app`.

Avatar names and shared parameter definitions are saved per avatar to `%LOCALAPPDATA%\VRChatOSCControl\shared_parameters.json`. When the avatar ID changes, the app loads that avatar's saved name and parameter set. Override the location with `VRCHAT_OSC_SHARED_PARAMETERS_FILE`.

When a saved VRCFury parameter is missing, the app can update its saved path to a unique, same-type OSCQuery match with the same path after the generated prefix. Numbered paths such as `VF147_Clothes/Jammies` and `VF_109/Clothes/Jammies`, as well as hashed paths such as `VF_f5vFx9ja_Clothes/Jammies`, are supported. Unavailable or ambiguous parameters are ignored for the session but kept in the saved list.

## Websocket Protocol

The default websocket URL is `wss://osccontrol.app/ws`; override it with `OSC_API_WS_URL`. Session creation sends the current avatar and the selected parameters, including their current values. On reconnect, the client also sends the disconnected session's `token` and its `resume_token` credential to reclaim that session:

```json
{
  "type": "register",
  "version": 1,
  "token": "<previous session token, when resuming>",
  "resume_token": "<credential from the previous registered response, when resuming>",
  "supporter_key": "<optional supporter key>",
  "password": "<optional supporter password, when using a supporter key>",
  "parameters": [
    {
      "path": "/avatar/parameters/Wave",
      "name": "Wave",
      "type": "bool",
      "value": true
    }
  ]
}
```

The API generates the session token and returns a `registered` message containing the session URL:

```json
{
  "type": "registered",
  "version": 1,
  "token": "grFMwOxz",
  "resume_token": "<resume credential>",
  "url": "http://osccontrol.app/t/grFMwOxz",
  "count": 16
}
```

Float and int parameter definitions may include `min` and `max` bounds. When omitted, the API uses `0`-`1` for floats and `0`-`255` for ints. Int definitions may also set `"slider": true` to show a slider instead of a value input:

```json
{
  "path": "/avatar/parameters/Speed",
  "name": "Speed",
  "type": "float",
  "min": 0.0,
  "max": 1.0,
  "value": 0.25
}
```

The desktop app provides optional min/max fields for float and int parameters, a slider checkbox for ints, and a Button checkbox for bools. Checked buttons are saved and sent as `"button": true` in registration and `add_parameters` messages, indicating that the backend should turn the parameter off on release. Unchecked options are omitted. Empty bounds are omitted from registration so the API defaults apply. A nonblank category is sent as the parameter's `category` string in both registration and `add_parameters` messages; blank categories are omitted.

The app puts the API-provided URL in the control session link and uses the token for subsequent updates. If the response omits `url`, the app falls back to the configured `control_url_template`. The app expects remote changes in this format:

If the initial websocket connection attempt receives HTTP 503 or closes with code 1013 and reason `instance draining`, the app retries up to three times to allow the load balancer to route it to another API shard. If an established websocket closes unexpectedly or receives a `{"type": "reconnect", "reason": "instance_draining"}` message, the app reconnects and re-registers the session using exponential backoff from `connection_retry_delay` (default 1 second) up to 30 seconds. During the server's 90-second grace period, it includes the previous session `token` and `resume_token` to reclaim the same session. Reconnection continues until the user ends the session, and parameter changes made while disconnected are sent after reconnecting.

After registration, and whenever the active avatar name changes, the app sends:

```json
{
  "type": "set_avatar_name",
  "name": "Avatar Alpha"
}
```

```json
{
  "type": "parameter_changed",
  "path": "/avatar/parameters/Wave",
  "name": "Wave",
  "parameter_type": "bool",
  "value": false
}
```

The app validates the path, name, and type against the active session, then sends the value to VRChat over OSC. Local OSC changes are reported to the API as:

```json
{
  "type": "update_parameter",
  "token": "<session token>",
  "path": "/avatar/parameters/Wave",
  "value": false
}
```

For each parameter, local updates are limited to one every 0.1 seconds. Changes
within that interval are coalesced, and the latest value is sent when the
interval ends. Values unchanged from the server's current value are not sent.

While the session is active, changes to the shared-parameter list are sent over the same websocket. Adding parameters uses the same parameter objects as registration, including their current values:

```json
{
  "type": "add_parameters",
  "token": "<session token>",
  "parameters": [
    {
      "path": "/avatar/parameters/Wave",
      "name": "Wave",
      "type": "bool",
      "value": true
    }
  ]
}
```

Removing selected parameters sends their OSC paths:

```json
{
  "type": "remove_parameters",
  "token": "<session token>",
  "paths": ["/avatar/parameters/Wave"]
}
```

When the avatar changes, the app sends `clear_parameters` and then adds the shared parameters saved for the new avatar. The clear message contains only its type and session token:

```json
{"type":"clear_parameters","token":"<session token>"}
```

Adding or removing parameters during an active session also updates that avatar's saved parameter file.

The default share link is `https://osccontrol.app/?token={token}`. Override it with `OSC_API_CONTROL_URL`, keeping `{token}` as the placeholder. The API's websocket endpoint and message schema must match this documented contract.

## Logs

Rotating logs are written to `%LOCALAPPDATA%\VRChatOSCControl\app.log`. INFO is the default level; set `VRCHAT_OSC_LOG_LEVEL=DEBUG` for more detail or use `WARNING`/`ERROR` to reduce it. Set `VRCHAT_OSC_LOG_FILE` to choose another log path. Session tokens and parameter values are not written to logs.

## Build Windows Executable

Install PyInstaller in the active environment and run the provided batch file:

```powershell
python -m pip install pyinstaller
.\make_exe.bat
```

The script builds a one-file, windowed executable under `dist` and bundles `resource/icon.ico`.

GitHub Actions builds set the window version from the selected tag (for example,
`v0.1.13` becomes `0.1.13`). Manually dispatched branch builds show
`development-` followed by the short commit SHA. Runs from source show
`development`.

## License

This project is source-available under the proprietary terms in [LICENSE](LICENSE). Source viewing, personal noncommercial use, and private modifications are permitted; redistribution and commercial use are not. Third-party dependencies remain under their respective licenses.