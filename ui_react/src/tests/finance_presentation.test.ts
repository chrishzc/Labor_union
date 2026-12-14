import { describe, expect, it } from 'vitest';
import { collectionStageLabels, financeMoney } from '../shared/finance_presentation';

describe('finance presentation contract', () => {
  it('distinguishes unknown amounts from known zero', () => {
    expect(financeMoney(null)).toBe('待確認');
    expect(financeMoney(undefined)).toBe('待確認');
    expect(financeMoney(0)).toBe('NT$ 0');
    expect(financeMoney(12_000n)).toBe('NT$ 12,000');
  });

  it('uses the same canonical labels for the original three collection stages', () => {
    expect(collectionStageLabels).toEqual({ deposit: '訂金', first: '第一期', second: '第二期' });
  });
});
