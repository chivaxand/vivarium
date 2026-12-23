# Password and HTTPS

## Password

`python3 vivarium.py --set-password` stores a hash of the password in `~/.config/vivarium/auth.json`. It takes effect at once, also on a running server, and ends all open sessions.

A session ends 7 days after its last use. After 5 wrong passwords the address has to wait, starting from 30 seconds.

## Certificate

`python3 vivarium.py --make-cert` needs `openssl`. It creates a certificate for the host name, `<name>.local` and the current network address, and a CA that signs it. Other names and addresses can be added:

```bash
python3 vivarium.py --make-cert 192.168.1.20 docker.example.com
```

The files are in `~/.config/vivarium/`. The key of the CA is never saved, so the CA cannot sign anything else.

## Trust the CA

Do this once on every device. Until then the browser shows a warning, and the connection is not protected from interception.

1. Copy `~/.config/vivarium/ca.crt` to the device, or open the page, accept the warning, log in and choose Help → Download certificate.
2. If you downloaded it from the page, compare its SHA-256 fingerprint with the one printed by `--make-cert` and at every start of the server.
3. Install it:

| System | Steps |
| --- | --- |
| macOS | Open the file, then in Keychain Access open the certificate and set Trust → Always Trust |
| iOS | Open the file, install it in Settings → Profile Downloaded, then turn it on in Settings → General → About → Certificate Trust Settings |
| Android | Settings → Security → Encryption & credentials → Install a certificate → CA certificate |
| Windows | Open the file → Install Certificate → Current User → Trusted Root Certification Authorities |
| Firefox | Settings → Privacy & Security → View Certificates → Authorities → Import |

## Renew

The certificate is valid for 825 days. Before it expires, or when the address of the host changes, run `--make-cert` again, restart Vivarium, install the new CA on the devices and remove the old one.

## Without HTTPS

`--insecure` allows network access without a password or without HTTPS. Anyone on the network can then read the traffic, and without a password control Docker.
