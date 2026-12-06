# Arquitetura do HA-AGENT

Sistema IoT com Home Assistant, MQTT, WhatsApp e um agente LLM local. Cada seção abaixo
foi pensada para virar um ou dois slides.

> **Situação em 30/11/2026.** Marcado com ✅ o que está implementado e testado,
> 🚧 o que está em andamento e ⏳ o que ainda falta.

---

## 1. Visão geral

O usuário conversa pelo WhatsApp em linguagem natural. Um agente LLM interpreta o
pedido, consulta os sensores no Home Assistant e aciona dispositivos pelo MQTT, sempre
dentro de regras de segurança escritas no código.

**Ideia central:** o modelo **interpreta**; o código **autoriza e executa**. As regras
críticas (alertas, confirmação, permissões) nunca dependem do LLM.

---

## 2. Diagrama geral

```
                     ┌──────────────────────────────────────┐
                     │            Docker (Mac)              │
 Sensor virtual ─────┼──► Mosquitto ◄──────► Home Assistant │
 (Python, simula     │    (broker MQTT,      (entidades,    │
  um ESP)            │     login + ACL)       dashboard,    │
                     │        ▲   │           histórico,    │
                     │        │   │           automações)   │
                     └────────┼───┼──────────────▲──────────┘
                              │   │              │ API REST
                   bot/entrada│   │bot/saida     │ (leituras)
                              │   ▼              │
 WhatsApp ◄──► Bot (Node.js, whatsapp-web.js) ◄──┘
                              │   ▲
                              ▼   │
                        Agente (Python) ──► Ollama (qwen2.5:7b, local)
                              │
                              └──► casa/dispositivo/<nome>/set (comandos)
```

| Componente | Tecnologia | Papel | Situação |
|---|---|---|---|
| Sensor virtual | Python, paho-mqtt | Gera temperatura e umidade, simula ventilador, lâmpada e bomba | ✅ |
| Broker | Mosquitto 2 (Docker) | Transporte de todas as mensagens, com login e ACL | ✅ |
| Home Assistant | Container oficial (Docker) | Entidades, dashboard, histórico, automações fixas | ✅ entidades e dashboard · ⏳ automações |
| Bot WhatsApp | Node.js, whatsapp-web.js | Ponte WhatsApp ↔ MQTT, sem lógica | 🚧 (dupla) |
| Agente | Python | Segurança, LLM e ferramentas | ✅ testado pelo terminal e por MQTT simulado |
| Modelo | Ollama, `qwen2.5:7b` | Interpretar linguagem natural e escolher ferramentas | ✅ |

---

## 3. Contrato de tópicos MQTT

| Tópico | Quem publica → quem assina | Conteúdo |
|---|---|---|
| `casa/sensor/temperatura` | sensor → HA | número (°C) |
| `casa/sensor/umidade` | sensor → HA | número (%) |
| `casa/sensor/status` | sensor → HA | `online`/`offline` (retido, last will) |
| `casa/dispositivo/<nome>/set` | HA ou agente → sensor | `ON`/`OFF` |
| `casa/dispositivo/<nome>/estado` | sensor → HA | `ON`/`OFF` confirmado (retido) |
| `simulador/cenario/set` | dashboard → sensor | nome do cenário |
| `simulador/cenario/estado` | sensor → HA | cenário atual (retido) |
| `bot/entrada` | bot → agente | JSON `{id, numero, nome, texto, timestamp}` |
| `bot/saida` | agente ou HA → bot | JSON `{numero, texto, origem, em_resposta_a}` |

`<nome>` = `ventilador`, `lampada` ou `bomba`.

---

## 4. Sensor virtual

- Curva diária suave (seno) + inércia do ambiente + ruído gaussiano, como um sensor real.
- Os atuadores afetam o ambiente: **ventilador −3 °C**, **bomba +15 % de umidade**.
- Cenários trocáveis pelo dashboard:

| Cenário | Efeito |
|---|---|
| `normal` | só a curva diária |
| `onda_de_calor` | +9 °C, passa dos 30 °C |
| `queda_de_umidade` | −30 % de umidade |
| `falha_de_sensor` | para de publicar e avisa `offline`; o HA mostra indisponível |

- Last will: se o script cair, o próprio broker avisa o HA.

---

## 5. Home Assistant

- Entidades declaradas em YAML (versionadas no repositório): 2 sensores, 1 sensor de
  conexão, 3 switches, seletor de cenário e seletor `modo_casa`.
- Dashboard em 3 abas: **Visão geral** (medidores, dispositivos, modo), **Histórico**
  (3 h, 24 h com média/mín/máx, acionamentos) e **Simulação** (cenário do sensor).
- ⏳ Automação fixa: temperatura ≥ 30 °C publica alerta em `bot/saida`, sem passar pelo
  agente (funciona mesmo com o LLM fora do ar).
- ⏳ Modos por contexto (desafio de criatividade): regras diferentes para `dormir`,
  `ausente` e `estufa`.

---

## 6. O agente em camadas

```
 bot/entrada
     ▼
 servico_mqtt.py   TRANSPORTE   JSON válido? duplicada (QoS 1)? mais de 120 s?
     ▼
 portao.py         SEGURANÇA    número autorizado? limite por minuto?
                   (sem LLM)    resposta "SIM" pendente? comando "/"?
     ▼
 agente.py         LLM          laço de tool calling (máx. 5 rodadas)
     ▼
 tools.py          EXECUÇÃO     validação, allowlist, regras de confirmação
     ▼
 ha.py (REST)  ·  atuadores.py (MQTT)
     ▼
 bot/saida
```

Cada camada só conhece a de baixo. Trocar o modelo, o transporte (MQTT → outro) ou o
canal (WhatsApp → terminal) não mexe nas outras. O `chat_terminal.py` usa o mesmo portão,
o que permite testar tudo sem WhatsApp.

---

## 7. Como funciona o tool calling

1. O agente manda ao modelo o histórico da conversa **e a descrição das ferramentas**
   (JSON Schema).
2. O modelo responde com texto **ou** com um pedido estruturado: "chame `ler_sensor`
   com `nome=temperatura`".
3. **O código** valida e executa; o resultado volta ao modelo.
4. O modelo escreve a resposta final.

O modelo nunca executa nada sozinho: ele só pede. Por isso é no código que ficam as
regras de segurança.

---

## 8. Ferramentas do agente

| Tool | Fonte | O que faz |
|---|---|---|
| `ler_sensor(nome)` | REST do HA | Valor atual; erro se o sensor estiver offline |
| `consultar_historico(sensor, horas)` | REST do HA | Média, mínimo, máximo e tendência, calculados em Python |
| `listar_dispositivos()` | REST do HA | Estado dos dispositivos e modo da casa |
| `controlar_dispositivo(nome, acao)` | MQTT | Liga/desliga; só diz "confirmado" quando o estado novo aparece no HA |
| `definir_modo(modo)` | REST do HA | Muda o modo da casa |
| `acao_condicional(sensor, operador, limite, dispositivo, acao)` | REST + MQTT | "Liga X se Y passar de N": o **código** lê, compara e executa |
| ⏳ `criar_alerta` | — | "Me avisa quando a umidade cair abaixo de 40 %" |

**Leituras pela API REST, comandos pelo MQTT.** O HA é a fonte da verdade (estado e
histórico); o MQTT é o canal de comando, com a ACL do broker como barreira extra.

---

## 9. Segurança (camadas de defesa)

| Medida do enunciado | Como foi feita | Situação |
|---|---|---|
| Números autorizados | Lista no `.env`; outros números são ignorados sem resposta | ✅ |
| Allowlist de ações | Só tools do registro; tópico montado no código; **ACL do broker** limita cada usuário aos seus tópicos | ✅ |
| Confirmação | Bomba e modo `ausente` exigem "SIM" do mesmo número em até 60 s; pergunta escrita pelo código; o "SIM" não passa pelo modelo | ✅ |
| Limite de mensagens | 6 por minuto por número | ✅ |
| Tempo máximo de acionamento | Desligar a bomba sozinho após X minutos | ⏳ |
| Log de auditoria | Hoje em tela, com horário, número, tools pedidas e resultados; falta gravar em arquivo | 🚧 |
| Fallback | Comandos `/status`, `/ligar`, `/desligar`, `/modo` sem LLM; se o modelo cair, o usuário é avisado | ✅ |

Defesas extras:

- **Segredos fora do código e do prompt:** senhas e token do HA só no `.env` (não
  versionado); o token nunca vai para o modelo.
- **Broker sem acesso anônimo:** um usuário por componente.
- **Robustez:** mensagens duplicadas ou antigas descartadas; um erro numa mensagem não
  derruba o serviço.

---

## 10. Escolha do modelo

| Modelo | Resultado nos testes |
|---|---|
| `qwen3:4b` (thinking) | Sempre "pensa": lento e com o raciocínio vazando na resposta |
| `qwen3:4b` instruct | Rápido, mas em pedidos condicionais dizia "liguei a bomba" **sem chamar a ferramenta** |
| **`qwen2.5:7b`** ✅ | Acertou condições verdadeiras e falsas; **4 a 6 s** por mensagem no Mac de 16 GB |

Rodar localmente: sem custo por mensagem, sem enviar dados da casa para a nuvem.

---

## 11. Alucinação: o problema e as defesas

**Problema observado:** o modelo afirmava ter ligado um dispositivo sem ter chamado a
ferramenta, ou escrevia a chamada como texto.

```
voce> liga a bomba se a umidade passou de 50
  modelo pediu: ler_sensor(umidade) → 58.4
agente> A umidade é 58.4%. Passou de 50%. Liguei a bomba.     ← nada foi ligado
```

**Defesas, da causa ao efeito:**

1. **Arquitetura:** `acao_condicional` tira do modelo a etapa difícil (encadear duas
   chamadas); a condição é avaliada no código.
2. **Prompt:** regras explícitas e exemplos (com cuidado: exemplos no formato de chamada
   foram copiados como texto pelo modelo).
3. **Checagem no código:** antes de entregar a resposta, o agente compara o texto com o
   que foi executado. "Liguei" sem ação confirmada, ou nome de ferramenta no texto, é
   rejeitado; o modelo tem uma chance de corrigir, e depois disso o código responde
   com uma mensagem segura.

```
  [alerta] afirmou ligar ou desligar algo sem acao confirmada por ferramenta
  [alerta] resposta descartada; usando resposta segura
agente> Nao consegui executar o pedido. Nenhuma acao foi feita; tente de novo.
```

---

## 12. Exemplo ponta a ponta

```
WhatsApp: "liga a bomba se a umidade passou de 55"
  bot → bot/entrada {numero, texto, ...}
  serviço: JSON ok, não duplicada, recente
  portão: número autorizado, dentro do limite, sem pendência, não é "/"
  agente: modelo pede acao_condicional(umidade, maior, 55, bomba, ligar)
  portão: bomba é sensível → guarda a ação e interrompe
  bot/saida: "Confirma ligar a bomba se a umidade estiver acima de 55? Responda SIM em até 60 s."

WhatsApp: "sim"
  portão: pendência do mesmo número, no prazo → executa (sem LLM)
  tool: lê 56.5 % > 55 → publica ON → simulador confirma → HA mostra "on"
  bot/saida: "Feito. Bomba: ligado."
  dashboard: switch da bomba ligado; umidade começa a subir
```

---

## 13. Tecnologias

| Camada | Tecnologia |
|---|---|
| Infraestrutura | Docker Compose |
| Broker | Eclipse Mosquitto 2 |
| Plataforma IoT | Home Assistant (container) |
| Sensor, agente | Python 3, paho-mqtt 2, python-dotenv, urllib (sem SDK de LLM) |
| Bot | Node.js, whatsapp-web.js |
| LLM | Ollama, qwen2.5:7b (Q4_K_M) |

---

## 14. Próximos passos até a entrega (09/12)

- ⏳ Automação fixa de ≥ 30 °C no Home Assistant.
- ⏳ Regras dos modos por contexto (dormir, ausente, estufa).
- ⏳ Tempo máximo de acionamento e log de auditoria em arquivo.
- ⏳ `criar_alerta`.
- 🚧 Integração com o bot do WhatsApp e teste ponta a ponta.
- ⏳ Documento, vídeo e parágrafo de uso responsável de IA.
