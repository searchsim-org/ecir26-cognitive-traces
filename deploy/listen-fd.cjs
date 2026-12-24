// With systemd socket activation, systemd opens the port and hands it over as file descriptor 3.
// Loaded with `node --require`. Without a socket from systemd the server listens as usual.
const { Server } = require('node:net')

if (Number(process.env.LISTEN_PID) === process.pid && process.env.LISTEN_FDS === '1') {
  const listen = Server.prototype.listen
  Server.prototype.listen = function (...args) {
    return listen.call(this, { fd: 3 }, args.find((arg) => typeof arg === 'function'))
  }
}
