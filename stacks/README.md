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
