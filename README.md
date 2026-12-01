# Agent DVR iCSee PTZ Bridge

Control iCSee and XMEye cameras from Agent DVR's Live View PTZ controls. The bridge accepts Dahua or Amcrest HTTP PTZ commands and sends them to the cameras over DVRIP (Sofia), including the encrypted variant used by some firmware. Multiple cameras share the same bridge IP and port. The PTZ username selects the camera.

Agent DVR connects to the camera's video stream separately. This setup uses a built-in PTZ controller and works with cameras that lack ONVIF.

## 1. Configure the cameras

From the project directory, copy the example configuration.

```sh
mkdir -p config
cp cameras.example.toml config/cameras.toml
chmod 600 config/cameras.toml
```

Edit `config/cameras.toml` with the LAN IP and local DVRIP credentials of each camera. Give each camera a unique `bridge_username`.

```toml
[server]
move_timeout = 3
# Optional. Limit requests to the Agent DVR source IP as seen by the bridge.
# allow_from = ["192.168.1.20/32"]

[cameras.doorbell]
bridge_username = "doorbell"
host = "192.168.1.101"
username = "admin"
password = "REPLACE_WITH_DOORBELL_CAMERA_PASSWORD"

[cameras.garage]
bridge_username = "garage"
host = "192.168.1.102"
username = "admin"
password = "REPLACE_WITH_GARAGE_CAMERA_PASSWORD"
```

`port` defaults to DVRIP TCP `34567`, `channel` to `0`, and `step` to `2`. Both cameras can use DVRIP channel `0`. The bridge sends a fallback stop after `move_timeout` seconds without a new movement command.

Keep the configuration out of Git. Since the HTTP password is ignored, use `allow_from` or a firewall to restrict access if the bridge is reachable by other devices.

## 2. Run with Docker

Replace `192.168.1.50` with the Docker host's LAN IP. The container listens on port `8080`. This example publishes it on port `80`, which matches Agent DVR's usual PTZ port. The configuration directory is mounted read-only.

```sh
bridge_ip=192.168.1.50

docker build -t agentdvr-icsee-ptz-bridge .
docker run -d \
  --name agentdvr-icsee-ptz-bridge \
  --restart unless-stopped \
  --user "$(id -u):$(id -g)" \
  --publish "$bridge_ip:80:8080" \
  --mount "type=bind,source=$PWD/config,target=/config,readonly" \
  agentdvr-icsee-ptz-bridge
```

If port `80` is already in use, publish another host port, for example `"$bridge_ip:8080:8080"`, and set **PTZ Port** in Agent DVR to that port.

Use `docker logs -f agentdvr-icsee-ptz-bridge` to check startup and camera errors. After editing `config/cameras.toml`, run `docker restart agentdvr-icsee-ptz-bridge` to reload it.

## 3. Configure Agent DVR

Open **Edit Camera → PTZ** for each camera.

| Setting | Doorbell | Garage |
| --- | --- | --- |
| Controller | Dahua SD59230S or Amcrest IP2M-841 | Same controller |
| PTZ URL | `http://192.168.1.50` | `http://192.168.1.50` |
| Port | `80` | `80` |
| Username | `doorbell` | `garage` |
| Password | `unused` | `unused` |

**Enter a nonempty PTZ Password.** Agent DVR needs a password in this field to send the username in its HTTP Basic header. Use a placeholder such as `unused`. The bridge uses the HTTP username for routing and ignores the HTTP password. The real camera password belongs in `config/cameras.toml`.

Use the same base PTZ URL for both cameras. The controller generates `/cgi-bin/ptz.cgi`, and the username determines which camera receives the command. See the [Agent DVR PTZ settings](https://www.ispyconnect.com/docs/agent/editing-cameras#ptz-pan-tilt-and-zoom) for the field locations.

## 4. Test from the Agent DVR host

Replace the example IP and include the published port if you changed it. Each camera should move left and then stop.

```sh
url='http://192.168.1.50/cgi-bin/ptz.cgi'

for camera in doorbell garage; do
  curl -fsS --basic -u "$camera:unused" \
    "$url?action=start&channel=0&code=Left&arg1=0&arg2=1&arg3=0"
  sleep 0.5
  curl -fsS --basic -u "$camera:unused" \
    "$url?action=stop&channel=0&code=ZoomWide&arg1=0&arg2=1&arg3=0"
done
```

- `200 OK` means the camera acknowledged the DVRIP command. Verify the movement in Live View.
- `401 Unauthorized` means the Basic header is missing or the username doesn't match a configured camera. Check both the PTZ Username and Password fields.
- `403 Forbidden` means the client address falls outside `allow_from`.
- `502 Bad Gateway` means the DVRIP command failed. Check the container logs for the camera name and error.

## Credits

The DVRIP client is adapted from David Buezas's original iCSee PTZ integration for Home Assistant. [dbuezas/icsee-ptz](https://github.com/dbuezas/icsee-ptz)

The HTTP commands follow iSpy's published Dahua and Amcrest PTZ profiles. [iSpy PTZ profiles](https://github.com/ispysoftware/iSpy/blob/5b5dfb8f1b94e302edb89c06f3808c086f254886/XML/PTZ2.xml)

[Upstream license notices](LICENSES.txt)
