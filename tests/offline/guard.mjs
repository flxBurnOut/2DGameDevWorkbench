import { appendFileSync } from 'node:fs';
import { Socket, isIP } from 'node:net';
import { Socket as Datagram } from 'node:dgram';

function checkHost(host) {
  if (host === 'localhost' || host === '::1' || (isIP(host) === 4 && host.startsWith('127.'))) return;
  if (process.env.FORGE_TRANSPORT_LOG) appendFileSync(process.env.FORGE_TRANSPORT_LOG, 'egress\n');
  throw new Error('External network blocked by offline gate');
}

const connect = Object.getOwnPropertyDescriptor(Socket.prototype, 'connect').value;
Socket.prototype.connect = function (...args) {
  const [dest, host] = Array.isArray(args[0]) ? args[0] : args;
  if (typeof dest === 'object' && !dest.path) checkHost(dest.host ?? 'localhost');
  if (typeof dest === 'number') checkHost(typeof host === 'string' ? host : 'localhost');
  return connect.apply(this, args);
};
Datagram.prototype.send = function () { checkHost('udp'); };
