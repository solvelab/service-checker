# Change: Alertmanager severity per provider

## Why
Issue #156. Todo incidente de serviço chega ao Alertmanager com `severity: warning`, qualquer que seja o provedor, e nenhuma variável muda isso: o valor é fixo no canal, e `severity` é uma label reservada, então `ALERTMANAGER_EXTRA_LABELS=severity=critical` é descartado. O plantão não separa a queda de um provedor do qual o negócio depende da queda de um que pode esperar, e o Alertmanager não consegue rotear as duas de forma diferente.

## What Changes
- Nova variável opcional `ALERTMANAGER_SEVERITY_BY_MODULE`, no formato `openai=critical,retell=critical`. Valores aceitos: `critical`, `warning` e `info`.
- O incidente, as repetições e a recuperação de um módulo listado levam a severidade configurada. Módulo fora da lista continua em `warning`.
- Falha de monitoramento continua `critical` para todo módulo.
- Par malformado, severidade inválida ou módulo que não está em `SERVICE_MONITOR_MODULES` é ignorado e vira aviso na subida; os pares válidos continuam valendo.

## Impact
- Affected specs: `notifications`.
- Affected code: `app/core/config.py`, `app/notifications/alertmanager/notifier.py`, testes, README do canal, `DOCKER.md`, `.env.example`, `deployment.example.yaml`.
- Compatibilidade: sem a variável, o alerta é idêntico ao de hoje.
- Inibição: a regra de exemplo do Alertmanager (`critical` inibe `warning` com o mesmo `alertname`) passa a calar os provedores em `warning` enquanto um `critical` estiver aberto, porque todos usam o mesmo `alertname`. O README do canal explica como incluir `module` em `equal`.
- Transição: a severidade faz parte da identidade do alerta no Alertmanager. Um incidente aberto no momento da mudança aparece duas vezes até o `endsAt` do antigo passar (cerca de 22 minutos com os valores padrão).
