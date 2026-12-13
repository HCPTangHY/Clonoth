const fs = require('fs');
const path = require('path');

function resolvePython() {
  const candidates = [
    path.join(__dirname, '.venv', 'bin', 'python'),
    path.join(__dirname, '.venv', 'Scripts', 'python.exe'),
  ];
  for (const bin of candidates) {
    if (fs.existsSync(bin)) return bin;
  }
  return process.platform === 'win32' ? 'python' : 'python3';
}

function getEnvValue(key) {
  if (process.env[key] !== undefined && String(process.env[key]).trim() !== '') {
    return String(process.env[key]).trim();
  }
  const envFile = path.join(__dirname, '.env');
  if (!fs.existsSync(envFile)) return '';
  for (const raw of fs.readFileSync(envFile, 'utf8').split(/\r?\n/)) {
    let line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    if (line.startsWith('export ')) line = line.slice(7).trim();
    const eq = line.indexOf('=');
    if (eq > 0 && line.slice(0, eq).trim() === key) {
      return line.slice(eq + 1).trim().replace(/^['"]|['"]$/g, '');
    }
  }
  return '';
}

function isTruthy(val) {
  return Boolean(val) && !/^(0|false|no|off)$/i.test(val);
}

const interpreter = resolvePython();

// Usage (initial start or env reload):
//   pm2 startOrReload ecosystem.config.js --update-env && pm2 save
const apps = [
  {
    name: 'clonoth',
    script: 'main.py',
    interpreter,
    args: '--no-shell',
    cwd: __dirname,
    treekill: false,
    kill_timeout: 10000,
    autorestart: true,
  },
];

if (Boolean(getEnvValue('DISCORD_TOKEN')) || isTruthy(getEnvValue('CLONOTH_WITH_DISCORD'))) {
  apps.push({
    name: 'clonoth-discord',
    script: 'adapters/discord/main.py',
    interpreter,
    cwd: __dirname,
    kill_timeout: 10000,
    min_uptime: '20s',
    max_restarts: 10,
    restart_delay: 5000,
    autorestart: true,
  });
}

module.exports = { apps };
