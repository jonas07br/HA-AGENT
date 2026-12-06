/**
 * Bot WhatsApp <-> MQTT
 *
 * O bot é SÓ uma ponte: não interpreta texto, não filtra números, não limita
 * mensagens, não trata comandos "/" e não responde sozinho. Tudo isso é do agente.
 *
 *   WhatsApp -> bot -> bot/entrada -> agente
 *   WhatsApp <- bot <- bot/saida   <- agente / Home Assistant
 */
require('dotenv').config();
const fs = require('fs');
const path = require('path');
const mqtt = require('mqtt');
const qrcode = require('qrcode-terminal');
const { Client, LocalAuth } = require('whatsapp-web.js');

// configuração (mesmos nomes de variáveis do simulador/.env.example)
const mqttHost = process.env.MQTT_HOST || 'localhost';
const mqttPort = process.env.MQTT_PORT || '1883';
const cfg = {
  mqttUrl: `mqtt://${mqttHost}:${mqttPort}`,
  mqttUser: process.env.MQTT_USER || 'bot',
  mqttPass: process.env.MQTT_PASSWORD || undefined,
  topicEntrada: process.env.TOPIC_ENTRADA || 'bot/entrada',
  topicSaida: process.env.TOPIC_SAIDA || 'bot/saida',
  topicStatus: process.env.TOPIC_STATUS || 'bot/status',
  // Só ligue se o ACL do usuário "bot" tiver "topic write bot/status"
  statusAtivo: process.env.STATUS_ENABLED === 'true',
};

const TAMANHO_MAX_FILA = 100;
// LID do WhatsApp: só dígitos (os vistos até agora têm 15; a folga é por segurança)
const FORMATO_NUMERO = /^\d{10,20}$/;

// log
const LOG_DIR = path.join(__dirname, 'logs');
fs.mkdirSync(LOG_DIR, { recursive: true });
function log(evento, dados = {}) {
  const linha = JSON.stringify({ ts: new Date().toISOString(), evento, ...dados });
  fs.appendFile(path.join(LOG_DIR, 'bot.log'), linha + '\n', () => {});
  console.log(linha);
}

if (!cfg.mqttPass) {
  log('config_sem_senha', { aviso: 'MQTT_PASSWORD vazio; o broker exige login (allow_anonymous false)' });
}

// MQTT
const opcoesMqtt = {
  username: cfg.mqttUser,
  password: cfg.mqttPass,
  reconnectPeriod: 3000,
};
if (cfg.statusAtivo) {
  // Last will: o broker publica "offline" se o bot cair sem se despedir
  opcoesMqtt.will = { topic: cfg.topicStatus, payload: 'offline', retain: true, qos: 1 };
}
const mqttClient = mqtt.connect(cfg.mqttUrl, opcoesMqtt);

mqttClient.on('connect', () => {
  log('mqtt_conectado', { url: cfg.mqttUrl, usuario: cfg.mqttUser });
  // Reinscreve a cada conexão ou reconexão
  mqttClient.subscribe(cfg.topicSaida, { qos: 1 }, (err, granted) => {
    if (err || (granted || []).some((g) => g.qos === 128)) {
      log('mqtt_subscribe_negado', { topico: cfg.topicSaida, erro: err ? err.message : 'ACL' });
    }
  });
  if (cfg.statusAtivo) {
    mqttClient.publish(cfg.topicStatus, 'online', { retain: true, qos: 1 });
  }
});
mqttClient.on('error', (e) => log('mqtt_erro', { erro: e.message }));
mqttClient.on('offline', () => log('mqtt_offline'));

// WhatsApp
const client = new Client({
  authStrategy: new LocalAuth({ dataPath: path.join(__dirname, '.wwebjs_auth') }),
  puppeteer: {
    headless: true,
    args: ['--no-sandbox', '--disable-setuid-sandbox'], // necessário em Docker/Linux
  },
});

let pronto = false;
const filaSaida = []; // mensagens de bot/saida recebidas antes do WhatsApp ficar pronto

client.on('qr', (qr) => {
  console.log('Escaneie o QR code (WhatsApp > Aparelhos conectados):');
  qrcode.generate(qr, { small: true });
});
client.on('authenticated', () => log('wa_autenticado'));
client.on('auth_failure', (m) => log('wa_falha_auth', { motivo: m }));
client.on('disconnected', (r) => {
  pronto = false;
  log('wa_desconectado', { motivo: r });
});
client.on('ready', async () => {
  pronto = true;
  log('wa_pronto');
  while (filaSaida.length) {
    await enviar(filaSaida.shift());
  }
});

/** Envia o texto, sem alterar, para o contato. `item` = { numero, texto, origem, em_resposta_a } */
async function enviar({ numero, texto, origem, em_resposta_a }) {
  try {
    // "numero" e o LID do contato (o WhatsApp nao entrega mais o telefone na mensagem),
    // entao o chat e "<lid>@lid". Nunca passar o LID pelo getNumberId: ele o trataria
    // como telefone e poderia achar o numero de outra pessoa
    const chatId = `${numero}@lid`;
    await client.sendMessage(chatId, texto);
    log('wa_enviado', { numero, origem, em_resposta_a, tamanho: texto.length });
  } catch (e) {
    log('wa_erro_envio', { numero, origem, em_resposta_a, erro: e.message });
  }
}

// WhatsApp -> MQTT (bot/entrada)
client.on('message', async (msg) => {
  try {
    // Não repassa: grupos, status e mensagens do próprio bot
    if (msg.fromMe || msg.isStatus || msg.from.endsWith('@g.us')) return;

    // Não repassa mídia: por enquanto, só texto
    if (msg.type !== 'chat') {
      log('ignorado_nao_texto', { tipo: msg.type, id: msg.id.id });
      return;
    }
    if (!msg.body) return;

    // A identidade do remetente e o LID ("<lid>@lid"), porque o WhatsApp nao entrega
    // mais o telefone. O campo continua se chamando "numero" no contrato, com os
    // digitos do LID. Mensagens sem LID sao ignoradas: a resposta iria para "<id>@lid"
    // e nao chegaria a quem mandou
    if (!msg.from.endsWith('@lid')) {
      log('entrada_sem_lid', { from: msg.from, id: msg.id.id });
      return;
    }
    const numero = msg.from.split('@')[0];
    if (!FORMATO_NUMERO.test(numero)) {
      log('entrada_sem_numero_valido', { from: msg.from, id: msg.id.id });
      return;
    }
    const contato = await msg.getContact();

    const payload = {
      id: msg.id.id,
      numero,
      texto: msg.body, // exatamente como chegou, sem trim nem alterações
      timestamp: msg.timestamp, // segundos Unix
    };
    if (contato.pushname) payload.nome = contato.pushname;

    mqttClient.publish(cfg.topicEntrada, JSON.stringify(payload), { qos: 1, retain: false });
    log('entrada_publicada', { id: payload.id, numero });
  } catch (e) {
    log('erro_message', { erro: e.message });
  }
});

// MQTT -> WhatsApp (bot/saida)
mqttClient.on('message', (topic, buf) => {
  if (topic !== cfg.topicSaida) return;

  // JSON inválido ou campo obrigatório ausente: ignora e registra, sem derrubar o processo
  let obj;
  try {
    obj = JSON.parse(buf.toString());
  } catch (_) {
    log('saida_json_invalido', { bruto: buf.toString().slice(0, 200) });
    return;
  }
  if (!obj || typeof obj !== 'object') {
    log('saida_json_invalido', { bruto: buf.toString().slice(0, 200) });
    return;
  }

  const numero = String(obj.numero ?? '');
  if (!FORMATO_NUMERO.test(numero)) {
    log('saida_numero_invalido', { numero: numero.slice(0, 20) });
    return;
  }
  if (typeof obj.texto !== 'string' || obj.texto.length === 0) {
    log('saida_sem_texto', { numero });
    return;
  }

  const item = {
    numero,
    texto: obj.texto,
    origem: obj.origem,
    em_resposta_a: obj.em_resposta_a,
  };

  if (!pronto) {
    if (filaSaida.length >= TAMANHO_MAX_FILA) {
      const descartada = filaSaida.shift();
      log('fila_cheia_descartou_mais_antiga', { numero: descartada.numero });
    }
    filaSaida.push(item);
    return;
  }
  enviar(item);
});

// encerramento limpo
async function encerrar() {
  log('encerrando');
  const fechar = async () => {
    mqttClient.end();
    await client.destroy().catch(() => {});
    process.exit(0);
  };
  if (cfg.statusAtivo) {
    mqttClient.publish(cfg.topicStatus, 'offline', { retain: true, qos: 1 }, fechar);
  } else {
    await fechar();
  }
}
process.on('SIGINT', encerrar);
process.on('SIGTERM', encerrar);

client.initialize();