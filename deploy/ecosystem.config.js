// pm2 processes of AI Catering v2 (docs/v2/10-deploy.md). v1 is not deployed here.
// Start / reload: pm2 startOrReload deploy/ecosystem.config.js --update-env && pm2 save
const path = require('path')

const root = path.resolve(__dirname, '..')
const common = { cwd: root, interpreter: 'none', autorestart: true, max_restarts: 20,
                 restart_delay: 3000, env: { PYTHONUNBUFFERED: '1' } }

module.exports = {
  apps: [
    { ...common, name: 'catering-v2-api', script: `${root}/.venv/bin/uvicorn`,
      args: 'v2.api.main:app --host 127.0.0.1 --port 8900' },
    { ...common, name: 'catering-v2-bot', script: `${root}/.venv/bin/python`,
      args: '-m v2.bot.main' },
  ],
}
