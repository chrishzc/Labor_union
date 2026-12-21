import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import SharedShiftTemplatesDialog from '../components/SharedShiftTemplatesDialog';
import { sharedShiftTemplatesClient } from '../api/orders/shared_shift_templates_client';

vi.mock('../api/orders/shared_shift_templates_client', () => ({
  sharedShiftTemplatesClient: { query: vi.fn(), replace: vi.fn() },
}));

const afternoon = { name: '下午班', start_time: '13:00', end_time: '17:00', end_day_offset: 0 as const };
const defaultProps = { locked: false, onApply: vi.fn(), onClose: vi.fn(), validateWindow: () => null };

describe('共用班次模板', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.setAttribute('open', ''); },
    });
    Object.defineProperty(HTMLDialogElement.prototype, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
  });
  afterEach(cleanup);

  it('承辦只能套用共用模板，不會發出設定寫入', async () => {
    vi.mocked(sharedShiftTemplatesClient.query).mockResolvedValue({ version: 1, can_manage: false, templates: [afternoon] });
    render(<SharedShiftTemplatesDialog {...defaultProps} />);
    fireEvent.click(await screen.findByRole('button', { name: '套用 下午班' }));
    expect(defaultProps.onApply).toHaveBeenCalledWith(afternoon);
    expect(defaultProps.onClose).toHaveBeenCalled();
    expect(screen.queryByText('＋ 新增模板')).toBeNull();
    expect(sharedShiftTemplatesClient.replace).not.toHaveBeenCalled();
  });

  it('管理員在鎖定案件仍可維護共用模板，但不能套用到該案件', async () => {
    vi.mocked(sharedShiftTemplatesClient.query).mockResolvedValue({ version: 1, can_manage: true, templates: [afternoon] });
    const revised = { ...afternoon, name: '新下午班' };
    vi.mocked(sharedShiftTemplatesClient.replace).mockResolvedValue({ version: 2, can_manage: true, templates: [revised] });
    render(<SharedShiftTemplatesDialog {...defaultProps} locked />);
    const apply = await screen.findByRole<HTMLButtonElement>('button', { name: '套用 下午班' });
    expect(apply.disabled).toBe(true);
    fireEvent.click(apply);
    expect(defaultProps.onApply).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '編輯 下午班' }));
    fireEvent.change(screen.getByLabelText('模板名稱'), { target: { value: '新下午班' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存模板' }));
    await screen.findByText('已儲存共用模板。');
    expect(sharedShiftTemplatesClient.replace).toHaveBeenCalledWith(1, [revised]);
  });
});
