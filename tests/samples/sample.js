// A sample module: braces in comments { should not count }
import fs from 'fs';
import { join, resolve } from "path";
const helper = require('./helper');

const RE = /[{}]+\/"/g;
const TEMPLATE = `brace { in ${fs.constants.F_OK ? `nested ${1 + 1} }` : "x"} template`;

export class Cache extends Map {
  static #count = 0;

  constructor(limit = 10) {
    super();
    this.limit = limit; /* } */
  }

  get size2() {
    return this.size * 2;
  }

  async fetch(key, { retries = 3 } = {}) {
    if (this.has(key)) {
      return this.get(key);
    }
    for (let i = 0; i < retries; i++) {
      const s = "}{";
    }
    return null;
  }

  static *keysOf(obj) {
    yield* Object.keys(obj);
  }
}

export function add(a, b) {
  return a + b;
}

async function* stream(source) {
  for await (const chunk of source) {
    yield chunk;
  }
}

export const double = (x) => x * 2;

const compose = (f, g) => (x) => {
  return f(g(x));
};

export default function main(argv) {
  function inner() {
    return 1;
  }
  return inner() / 2 / 1;
}

module.exports = { add };
