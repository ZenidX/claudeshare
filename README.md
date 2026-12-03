# ClaudeShare

Sirve para controlar el uso de una suscripción de Claude Code compartida.

- `server/`: FastAPI + SQLite. Recibe los reportes de cada dispositivo, reparte el % semanal y sirve el panel de administración en `/`, detrás de tinyauth (sso.zenidx.com).
- `plugin/`: el plugin `cuota-compartida`. Al acabar cada turno manda en segundo plano el coste de la sesión y el % semanal y de 5 h de la cuenta. No bloquea nada; quien pasa su cuota recibe un aviso una vez por semana. Barra opcional y comando `/cuota`.

## Cómo reparte el uso

Cada subida del % semanal se reparte entre los dispositivos según el coste que reportaron en ese intervalo.

Para estimar cuánto % corresponde a cada dólar, toma la mediana de los intervalos cortos en los que solo gastó un dispositivo. Si en un intervalo el % sube más de lo que explica el coste (con un margen del 30 %), el exceso va a «otros», que es el uso de la cuenta sin el plugin.

Todo es una estimación: el coste lo calcula cada Claude Code en local.

## Despliegue

1. Copia `server/` a `/opt/zenidx/apps/claudeshare` en el VPS.
2. Ejecuta `docker compose up -d --build`. Traefik lo publica en claude.zenidx.com: el panel pasa por tinyauth y las rutas de los dispositivos no.

## Instalar el plugin

```
/plugin marketplace add ZenidX/claudeshare
/plugin install cuota-compartida@claudeshare
```

## Alta de un dispositivo

1. En el panel, «Dar de alta» genera un token. Se muestra una sola vez.
2. En el Claude Code del dispositivo, instala el plugin (arriba).
3. Abre `/config` → cuota-compartida y rellena «Servidor» y «Token».
