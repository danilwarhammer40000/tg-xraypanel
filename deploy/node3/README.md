# Приёмник подписок для ноды 3

Бот (core/subscription.py, `subscription.pull` в данных) собирает на trust шифрованный и подписанный архив:
`s/`, `json/` и `clients.json` (UUID и имя клиента для Reality-инбаунда). Нода 3 забирает его по HTTP, не пуская trust по SSH.

Установка: `sub-pull.sh` -> /usr/local/bin (755), `sub-pull.service` и `sub-pull.timer` -> /etc/systemd/system,
затем создать /etc/sub-pull.conf и /etc/sub-pull.allowed по `*.example`, положить приватный ключ age в /root/pull.key,
`systemctl daemon-reload && systemctl enable --now sub-pull.timer`.

Нужны: jq, flock, ssh-keygen, age, curl, rsync, xray. Пробный прогон без изменений: `DRY=1 /usr/local/bin/sub-pull.sh`.
Принудительно применить без сравнения подписи: `FORCE=1 /usr/local/bin/sub-pull.sh`.
Приёмник проверяет подпись, формат и размер списка, делает бэкап config.json.bak-sync, проверяет конфиг `xray run -test`
и откатывается, если Xray не поднялся.
