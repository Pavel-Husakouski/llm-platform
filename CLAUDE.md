# llm-platform — соглашения проекта

## Новый сервис: DNS-имя + README

При добавлении любого нового сервиса в платформу всегда делай оба шага:

1. **Локальное DNS-имя.** Клади `IngressRoute` в `deploy/edge` с правилом
   `Host(\`<name>.llm.internal\`)` — иначе сервис снаружи недоступен: наружу ходит только
   через edge (Traefik на hostPort 80/443 терминирует TLS по wildcard `*.llm.internal` и
   роутит по Host-заголовку). DNS-запись тоже добавь явно: `address=/<name>.llm.internal/192.168.50.195`
   в `deploy/dns/dnsmasq.yaml` (там список, wildcard-записи для DNS нет).
2. **Запись в README.md.** Отмечай сервис в `README.md`: строка в таблице «Кластер»
   (URL `<name>.llm.internal`) и, если это модель, в разделе «Модели» (alias в LiteLLM,
   устройство CPU/GPU, каталог манифестов).

DNS-имя без записи в README, как и запись без DNS-имени, — не считается законченной работой.
