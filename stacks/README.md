# Stosy Docker Compose (`stacks/`)

Ten katalog zawiera deklaratywne definicje stosów wdrażanych przez Ansible do `/srv/stacks/` w **Etapie W2** (pilot QoL: `Caddy`, `ntfy`, `Radicale`, `Vikunja`).

## Obowiązkowa zasada bezpieczeństwa sieciowego

Docker domyślnie manipuluje regułami `iptables`, przez co opublikowanie portu jako `-p 8080:80` wystawia kontener na wszystkich interfejsach i **omija zaporę UFW** na karcie Wi-Fi.

Aby zachować model **Zero Trust** na Lenovo G580:
- Każdy publikowany port w `compose.yml` **musi** być przypięty wyłącznie do `127.0.0.1` lub do konkretnego adresu IP interfejsu `tailscale0` z bezpiecznikiem `:?` (fail-closed przy braku zmiennej środowiskowej).
- Usługi backendowe (`ntfy`, `Radicale`, `Vikunja`) **nie publikują żadnych portów na hoście** — łączą się wyłącznie przez wspólną sieć Docker `proxy` za reverse proxy `Caddy`.
- **Nigdy** nie publikujemy portów bez jawnego adresu powiązania (`0.0.0.0`).

## Wdrożone stosy

- **`caddy/` (Faza W2.1):** wieloetapowy obraz `caddy:2.11-alpine` z wtyczką `caddy-dns/cloudflare`, certyfikat wildcard `*.home.konzi.dev` (Let's Encrypt DNS-01), nasłuch wyłącznie na `${TAILSCALE_IP:?}` (`80/tcp`, `443/tcp`, `443/udp`), modularny katalog `conf.d/*.caddy` oraz wspólna sieć `proxy`.
- **`ntfy/` (Faza W2.2):** przypięty obraz `binwiederhier/ntfy:v2.38.3` (non-root `1000:1000`, `cap_drop: ALL`, `read_only: true`, limit `128m`, healthcheck `/v1/health`) wyłącznie w sieci `proxy` za `ntfy.home.konzi.dev`; polityka `deny-all`, 3 tematy intencyjne (`alerts`, `jobs`, `reminders`), token `write-only` dla `/usr/local/bin/homelab-notify`, złota zasada odwołań (*recovery* `low` po ustąpieniu incydentu), histereza UPS `5/5 min` oraz codzienna przypominajka `Weekly Reflect` o `20:00`.
- **`radicale/` (Faza W2.3):** przypięty obraz `tomsquest/docker-radicale:3.9.3.1` (non-root `1000:1000`, `TAKE_FILE_OWNERSHIP=false`, `cap_drop: ALL`, `read_only: true`, `init: true`, limit `128m`) wyłącznie w sieci `proxy` za `cal.home.konzi.dev` (z przekierowaniami `301` dla `/.well-known/caldav` i `/.well-known/carddav`); autoryzacja `htpasswd + bcrypt` (słownik `radicale_users` w `SOPS`), `auth.delay = 1`, izolacja `owner_only`, `web = internal` oraz płaskie pliki kolekcji w `/srv/stacks/radicale/data/collections` objęte backupem Restic.
