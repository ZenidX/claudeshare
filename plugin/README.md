# cuota-compartida

Plugin de Claude Code para una suscripción de Claude compartida. Al acabar cada turno manda, en segundo plano, el coste estimado de la sesión y el % semanal de la cuenta al servidor de quien la comparte. En su panel se ve cuánto ha gastado cada dispositivo y cuánto «otros» (uso sin el plugin).

No bloquea nada y no cambia cómo se usa Claude Code. Si alguien pasa su cuota, le aparece un aviso discreto una vez por semana. Si el servidor no responde, no pasa nada.

## Instalación

1. `/plugin marketplace add <repo o carpeta>`
2. `/plugin install cuota-compartida@claudeshare`
3. `/config` → cuota-compartida: rellena «Servidor» y «Token» (el token te lo da quien comparte la cuenta).

Opcional: `/cuota` muestra el reparto, y en `/config` se puede activar la barra encima del prompt.
