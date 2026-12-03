const VARIANTES: Record<string, string> = {
  a: 'aáàâã',
  e: 'eéèê',
  i: 'iíì',
  o: 'oóòôõ',
  u: 'uúùü',
  c: 'cç',
};

/** Expressão regular para o filtro `imatch` (sem diferença de maiúsculas) que acha o termo com
 *  ou sem acento: "jose" acha "José" e vice-versa. O banco não tem a extensão `unaccent`. */
export function padraoSemAcento(termo: string): string {
  return [...termo.normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase()]
    .map((ch) => (VARIANTES[ch] ? `[${VARIANTES[ch]}]` : ch.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')))
    .join('');
}
