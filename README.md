# HA-AGENT

Sistema IoT inteligente com **Home Assistant, MQTT, WhatsApp e um agente LLM**. O usuário
conversa pelo WhatsApp em linguagem natural, e o agente consulta os sensores, controla
dispositivos e decide quais ações executar, sempre dentro de limites de segurança.

Projeto da Unidade III da disciplina Tecnologias de Comunicação para IoT (IMD0907)

## O que o sistema faz

- Gera e publica temperatura e umidade em MQTT (sensor virtual simulando um ESP).
- Mostra os dados em um dashboard no Home Assistant, com histórico e controles.
- Envia alertas automáticos pelo WhatsApp quando uma condição crítica é detectada (por
  exemplo, temperatura acima de 30 °C), por uma automação fixa que não depende do LLM.
- Permite controlar dispositivos (ventilador, lâmpada, bomba d'água) por mensagens no
  WhatsApp.
- Entende pedidos em linguagem natural por meio de um agente LLM com ferramentas,
  inclusive ações condicionais ("liga se passar de 28°") e alertas personalizados ("me
  avisa quando...").
- Tem **modos por contexto** (normal, dormir, ausente, estufa), com regras diferentes em
  cada um.
- Usa sensores do celular (Companion App do Home Assistant): **presença**, que troca o
  modo da casa sozinha ao sair e ao voltar, e **pressão atmosférica**, que o agente usa
  para responder "vai chover?".

Exemplos de mensagens:

- "Tá quente aí? Liga o ventilador se passar de 28°."
- "Como foi a temperatura nas últimas 3 horas?"
- "Me avisa quando a umidade cair abaixo de 40%."
- "Vou dormir." / "Tem alguém em casa?" / "Vai chover?"

## Arquitetura

```
Sensor virtual --MQTT--> Mosquitto <--> Home Assistant <-- Celular (Companion App)
                            ^  |              ^
                            |  v              | API REST (leitura de estado e histórico)
WhatsApp <--> Bot (whatsapp-web.js) <--MQTT--> Agente LLM (Ollama + tools)
```

| Componente | Função |
|---|---|
| **Sensor virtual** (`simulador/`) | Script que simula um ESP: publica temperatura e umidade, com os cenários `normal`, `onda_de_calor`, `queda_de_umidade` e `falha_de_sensor`, e simula os atuadores. |
| **Mosquitto** | Broker MQTT com usuário e ACL para cada componente. |
| **Home Assistant** (`homeassistant/`) | Entidades MQTT, dashboard, histórico e automações fixas. As regras críticas ficam aqui e não dependem do LLM. |
| **Bot WhatsApp** (`bot/`, Node.js, `whatsapp-web.js`) | Ponte entre o WhatsApp e o MQTT, nos tópicos `bot/entrada` e `bot/saida`. Não decide nada. Identifica o contato pelo LID do WhatsApp. |
| **Agente LLM** (`agente/`, Python) | Escuta `bot/entrada`, passa pelo portão de segurança, chama o modelo, executa as ferramentas e responde em `bot/saida`. |
| **Modelo** (Ollama, local) | `qwen2.5:7b`. Também testamos `hermes3:8b` (errou mais no schema e em pedidos implícitos) e `qwen3.5:9b` (raciocina melhor, mas lento demais em um Mac de 16 GB). |

Mais detalhes em [ARQUITETURA.md](ARQUITETURA.md).

### Ferramentas do agente

| Ferramenta | O que faz | Pede SIM? |
|---|---|---|
| `ler_sensor` | Valor atual de temperatura, umidade ou pressão (com a conversão para mmHg) | não |
| `consultar_historico` | Média, mínimo, máximo e tendência das últimas horas | não |
| `listar_dispositivos` | Estado de ventilador, lâmpada e bomba, e o modo da casa | não |
| `ver_presenca` | Quem está em casa e há quanto tempo, pelo celular | não |
| `controlar_dispositivo` | Liga ou desliga um dispositivo; se ele já estiver no estado pedido, não envia comando | ao ligar a bomba |
| `acao_condicional` | Lê um sensor e só age se a condição for verdadeira ("liga se passar de 28") | ao ligar a bomba |
| `definir_modo` | Muda o modo da casa e devolve as regras automáticas do modo | ao ativar `ausente` |
| `criar_alerta` | Avisa o usuário quando um sensor passar de um limite (dispara uma vez, vale 24 h, até 5 por número) | não |

### Comandos diretos

Funcionam sem o LLM (fallback):

| Comando | Efeito |
|---|---|
| `/status` | Sensores, dispositivos, modo e presença |
| `/ligar <ventilador\|lampada\|bomba>` | Liga o dispositivo |
| `/desligar <ventilador\|lampada\|bomba>` | Desliga o dispositivo |
| `/modo <normal\|dormir\|ausente\|estufa>` | Muda o modo |
| `/ajuda` | Lista os comandos |

### Automações fixas do Home Assistant

| Pacote | Regra |
|---|---|
| `alertas.yaml` | Avisa no WhatsApp quando a temperatura passa de 30 °C por 20 s (no máximo um alerta a cada 10 min) e quando ela volta abaixo de 28 °C |
| `limites.yaml` | Desliga a bomba após 10 min e o ventilador após 60 min ligados |
| `modos.yaml` | Dormir: apaga a lâmpada e liga o ventilador acima de 26 °C (desliga abaixo de 24 °C). Ausente: desliga tudo. Estufa: bomba mantém a umidade entre 50 e 65 % e ventilador liga acima de 28 °C |
| `presenca.yaml` | Fora de casa por 5 min: modo ausente. Voltou: modo normal. Avisa no WhatsApp nos dois casos |

## Segurança

O agente roda com várias camadas de proteção:

- **números autorizados:** só os LIDs em `NUMEROS_AUTORIZADOS` são atendidos; os outros
  são ignorados sem resposta;
- **allowlist de ações:** o modelo só chama as ferramentas declaradas, e cada uma valida
  os argumentos de novo (nunca publica em tópicos MQTT arbitrários);
- **confirmação:** ligar a bomba e ativar o modo ausente viram uma pendência que só o
  "SIM" do mesmo número executa, em até 60 s. O "SIM" nunca passa pelo modelo;
- **limites:** 6 mensagens por minuto por número, tempo máximo de acionamento no HA e
  no máximo 5 alertas personalizados por número;
- **log de auditoria:** `agente/logs/auditoria.jsonl` registra quem pediu, o caminho da
  mensagem, as ferramentas e argumentos, o que foi executado e a resposta;
- **fallback:** se o Ollama cair, o agente responde com os comandos diretos e as
  automações do HA continuam funcionando.

Segredos (`.env`, sessão do WhatsApp, `secrets.yaml`, `.storage/` do HA), o log de
auditoria e os alertas criados (têm números) não são versionados.

## Limitações conhecidas

- O agente não guarda histórico: cada mensagem é tratada sozinha, então seguimentos como
  "e a umidade?" não funcionam.
- O modelo de 7B às vezes afirma uma ação sem chamar a ferramenta (ex.: diz que mudou o
  modo e não mudou). As ações em si só acontecem pelas ferramentas, e as regras críticas
  ficam no HA.
- Depois de reiniciar o HA, a presença mostra o tempo desde o reinício, e os gatilhos
  com duração (`for`) recomeçam a contagem.

## Como rodar

Pré-requisitos: Docker (Docker Desktop, OrbStack ou Colima) e Python 3.

**1. Criar os usuários do broker** (o arquivo `passwd` não é versionado). Cada comando
pede a senha duas vezes. Use uma senha diferente para cada usuário e guarde-as.

O primeiro usuário é criado com `-c`, que cria o arquivo:

```bash
docker run --rm -it -v "$PWD/mosquitto/config:/mosquitto/config" eclipse-mosquitto:2 \
  mosquitto_passwd -c /mosquitto/config/passwd homeassistant
```

Os outros três vão **sem `-c`**. Com `-c`, o arquivo seria recriado e o usuário anterior
apagado:

```bash
for u in simulador bot agente; do
  docker run --rm -it -v "$PWD/mosquitto/config:/mosquitto/config" eclipse-mosquitto:2 \
    mosquitto_passwd /mosquitto/config/passwd $u
done
```

Para conferir (devem aparecer os 4 nomes; a senha fica só como hash):

```bash
cut -d: -f1 mosquitto/config/passwd
```

Para trocar a senha de um usuário depois, rode o comando sem `-c` só para ele.

Onde cada senha é usada:

| Usuário | Onde a senha vai |
|---|---|
| `homeassistant` | Só na tela da integração MQTT do HA (passo 3) |
| `simulador` | `simulador/.env` |
| `bot` | `bot/.env` |
| `agente` | `agente/.env` |

As permissões de cada usuário estão em `mosquitto/config/acl`.

**2. Subir o broker e o Home Assistant:**

```bash
docker compose up -d
docker compose logs -f mosquitto
```

**3. Configurar o Home Assistant:** abrir `http://localhost:8123`, criar a conta e
adicionar a integração **MQTT** (Configurações > Dispositivos e serviços) com servidor
`mosquitto`, porta `1883`, usuário `homeassistant` e a senha criada no passo 1.

**4. Rodar o sensor virtual:**

```bash
cd simulador
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# editar .env com a senha do usuário "simulador"
python sensor_virtual.py
```

O cenário pode ser trocado pelo dashboard (aba Simulação), por
`python sensor_virtual.py --cenario onda_de_calor` ou publicando o nome do cenário em
`simulador/cenario/set`.

**5. Completar o Home Assistant:**

- Copiar `homeassistant/secrets.yaml.example` para `homeassistant/secrets.yaml` e pôr os
  LIDs que recebem os alertas automáticos. Para descobrir um LID, mande uma mensagem ao
  bot com o agente rodando e veja a linha `[bloqueado] numero nao autorizado` no log.
- Criar um token em Perfil > Segurança > Tokens de acesso de longa duração. Ele vai no
  `agente/.env`.
- Opcional: instalar o Companion App do HA no celular para ter presença e pressão. Os
  pacotes usam `person.jonas` e o sensor de pressão do iPhone do Jonas; com outro celular,
  troque esses nomes em `homeassistant/packages/presenca.yaml` e em `agente/tools.py`.
- Reiniciar o HA para carregar os pacotes (`docker compose restart homeassistant`).

**6. Rodar o bot do WhatsApp** (Node 18 ou mais novo):

```bash
cd bot
npm install
cp .env.example .env
# editar .env com a senha do usuário "bot"
npm start
```

Na primeira vez aparece um QR code no terminal: escaneie com o WhatsApp (Aparelhos
conectados). A sessão fica em `bot/.wwebjs_auth/`, que não é versionada.

**7. Rodar o agente:**

```bash
ollama pull qwen2.5:7b
cd agente
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# editar .env: senha do usuário "agente", token do HA e NUMEROS_AUTORIZADOS
python servico_mqtt.py
```

Para testar sem o WhatsApp, `python chat_terminal.py` conversa com o agente pelo
terminal, passando pelo mesmo portão de segurança (`--numero` simula outro remetente).

## Autores
  ### Jonas Rafael Silva Cavalcanti


  ### RAFAEL SILVA BRITTO

## Uso de IA

O desenvolvimento foi assistido pelo Claude Code (Anthropic), usado como par de
programação e como ferramenta de estudo. Na configuração do Home Assistant, o assistente
serviu para entender a plataforma e descobrir o que dava para fazer com ela (pacotes,
automações, presença pelo celular, dashboard). O simulador do sensor também foi feito
com a ajuda dele. No agente, o assistente escreveu boa parte do código em Python (tools,
portão de segurança, serviço MQTT e alertas), ajudou a diagnosticar falhas a partir dos
logs e redigiu a documentação de arquitetura. As decisões foram nossas: a escolha do
modelo depois de testar três opções, as regras de segurança, a remoção da checagem
heurística das respostas e a recusa de sugestões que não serviam ao projeto. Todo o
comportamento foi testado no sistema real (WhatsApp, Home Assistant e Ollama) antes de
ser aceito, e o prompt final do agente foi escrito por nós.

