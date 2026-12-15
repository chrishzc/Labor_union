// @vitest-environment node
import { readFileSync } from 'node:fs';
import { describe, expect, it, vi } from 'vitest';

describe('Zod under strict CSP', () => {
  it.each(['main.tsx', 'preview_main.tsx'])('loads the shared initializer before schema imports in %s', entry => {
    const source = readFileSync(new URL(`../${entry}`, import.meta.url), 'utf8');
    expect(source.match(/^import .*;$/m)?.[0]).toBe("import './zod_csp_init';");
  });

  it('parses a normal object and rejects an invalid object without probing Function', async () => {
    await import('../zod_csp_init');
    const { z } = await import('zod');
    const blocked = vi.fn(() => { throw new EvalError('Dynamic code generation is disabled'); });
    vi.stubGlobal('Function', new Proxy(Function, { construct: blocked, apply: blocked }));
    try {
      const schema = z.strictObject({ id: z.string(), amount: z.number() });
      const valid = schema.safeParse({ id: 'refund', amount: 12000 });
      const invalid = schema.safeParse({ id: 'refund', amount: '12000' });
      vi.unstubAllGlobals();
      expect(valid).toEqual({ success: true, data: { id: 'refund', amount: 12000 } });
      expect(invalid.success).toBe(false);
      expect(blocked).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
