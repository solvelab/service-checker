## ADDED Requirements

### Requirement: Alertmanager severity per module
O sistema SHALL permitir configurar, por módulo, a label `severity` dos incidentes de serviço enviados ao Alertmanager, com os valores `critical`, `warning` e `info`. O alerta, as repetições e a recuperação de um módulo SHALL levar a mesma severidade. Um módulo sem severidade configurada SHALL usar `warning`. Uma falha de monitoramento SHALL continuar `critical`, qualquer que seja a configuração do módulo.

#### Scenario: Módulo configurado como crítico
- **WHEN** `openai` está configurado como `critical` e um componente da OpenAI entra em incidente
- **THEN** o alerta sai com `severity: critical`

#### Scenario: Módulo fora da configuração
- **WHEN** só `openai` está configurado e um componente de `retell` entra em incidente
- **THEN** o alerta de `retell` sai com `severity: warning`

#### Scenario: Recuperação
- **WHEN** um incidente enviado como `critical` se recupera
- **THEN** a recuperação leva o mesmo conjunto de labels, e o Alertmanager resolve o alerta

#### Scenario: Falha de monitoramento
- **WHEN** `openai` está configurado como `info` e o checker não consegue consultar a OpenAI
- **THEN** o alerta de falha de monitoramento sai com `severity: critical`

### Requirement: Report invalid severity configuration
O sistema SHALL ignorar cada entrada inválida da configuração de severidade — par malformado, severidade fora da lista aceita ou módulo ausente de `SERVICE_MONITOR_MODULES` — e SHALL registrar um aviso na subida para cada uma, sem impedir o início do serviço nem descartar as entradas válidas. Quando um módulo aparece mais de uma vez, a última entrada válida SHALL valer e um aviso SHALL citar a que foi substituída.

#### Scenario: Entrada inválida junto de uma válida
- **WHEN** a configuração é `openai=critical,retell=urgent`
- **THEN** o serviço sobe, `openai` fica `critical`, `retell` fica `warning` e um aviso cita `retell` e o valor recusado

#### Scenario: Módulo repetido
- **WHEN** a configuração é `openai=critical,openai=info`
- **THEN** `openai` fica `info` e um aviso cita a severidade substituída

#### Scenario: Módulo não monitorado
- **WHEN** a configuração cita um módulo que não está em `SERVICE_MONITOR_MODULES`
- **THEN** a entrada é ignorada e um aviso cita o módulo
