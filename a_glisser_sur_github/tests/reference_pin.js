// Référence indépendante de l'algorithme du PIN.
//
// Reproduit trait pour trait `hashPin_` de EPARGNE_Code_COMPLET_v7_18_25.gs :
//   courant = sha256_hex(sel + '|' + pin)
//   <iter> fois : courant = hmac_sha256_hex(message=courant, clé=sel)
//
// Node et Apps Script partagent la même sémantique HMAC-SHA256 : ce script sert
// de témoin pour comparer l'implémentation Python.
//
//   node reference_pin.js '[["1234","sel",600]]'

const crypto = require('crypto');

function sha256Hex(t) {
  return crypto.createHash('sha256').update(String(t), 'utf8').digest('hex');
}

function hmacSha256Hex(message, secret) {
  return crypto.createHmac('sha256', String(secret))
    .update(String(message), 'utf8').digest('hex');
}

function hashPin(pin, sel, iterations) {
  const iter = Number(iterations) || 600;
  let courant = sha256Hex(String(sel) + '|' + String(pin));
  for (let i = 0; i < iter; i++) {
    courant = hmacSha256Hex(courant, String(sel));
  }
  return courant;
}

const cas = JSON.parse(process.argv[2] || '[]');
process.stdout.write(JSON.stringify(cas.map(([pin, sel, iter]) => hashPin(pin, sel, iter))));
