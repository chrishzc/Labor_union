import { act, fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { LineNotificationTemplateEditor } from '../components/LineNotificationTemplateEditor';
import type { LineNotificationTemplateClient, LineNotificationTemplateData } from '../api/line_notification_rules/line_notification_template_client';

const plain: LineNotificationTemplateData = {
  rule_id: 'plain', template_id: 'plain-template', name: 'Text notice',
  content: '普通文字', revision: 1, variables: [], sample_preview: '',
};
const structured: LineNotificationTemplateData = {
  rule_id: 'structured', template_id: 'structured-template', name: 'Structured notice',
  content: '{"body":"結構文案"}', revision: 2, variables: [], sample_preview: '',
  fields: [{ id: 'body', label: '內文', content: '結構文案', max_length: 100 }],
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

describe('LINE 通知訊息模板的狀態邊界', () => {
  it('切換文字至結構模板時清空前一規則狀態，且舊儲存結果不得覆蓋新模板', async () => {
    const oldSave = deferred<LineNotificationTemplateData>();
    const newLoad = deferred<LineNotificationTemplateData>();
    const client: LineNotificationTemplateClient = {
      get: vi.fn().mockResolvedValueOnce(plain).mockReturnValueOnce(newLoad.promise),
      update: vi.fn().mockReturnValue(oldSave.promise),
    };
    const { rerender } = render(<LineNotificationTemplateEditor ruleId="plain" client={client} />);
    fireEvent.change(await screen.findByRole('textbox', { name: '訊息內容編輯' }), { target: { value: '舊草稿' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存訊息內容' }));
    expect(client.update).toHaveBeenCalledWith('plain', { content: '舊草稿', expected_revision: 1 });
    rerender(<LineNotificationTemplateEditor ruleId="structured" client={client} />);
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    expect(screen.queryByText('版本 Rev.1')).not.toBeInTheDocument();
    await act(async () => newLoad.resolve(structured));
    expect(await screen.findByRole('textbox', { name: '內文 1' })).toHaveValue('結構文案');
    await act(async () => oldSave.resolve({ ...plain, content: '舊草稿', revision: 3 }));
    expect(screen.getByRole('textbox', { name: '內文 1' })).toHaveValue('結構文案');
    expect(screen.queryByText('通知訊息內容已成功儲存！')).not.toBeInTheDocument();
    expect(screen.getByText('版本 Rev.2')).toBeInTheDocument();
  });

  it.each(['not JSON', 'null', '[]', '"text"', '{"body":42}'])('拒絕不合法結構內容 %s，並可重新填寫後儲存', async (invalid) => {
    const update = vi.fn().mockResolvedValue({ ...structured, content: '{"body":"修正文案"}', revision: 3 });
    const client: LineNotificationTemplateClient = {
      get: vi.fn().mockResolvedValue({ ...structured, content: invalid }),
      update,
    };
    render(<LineNotificationTemplateEditor ruleId="structured" client={client} />);
    const body = await screen.findByRole('textbox', { name: '內文 1' });
    expect(body).toHaveValue('');
    expect(screen.getByText('（尚未輸入內容）')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '儲存訊息內容' }));
    expect(screen.getByRole('alert')).toHaveTextContent('JSON');
    expect(update).not.toHaveBeenCalled();
    fireEvent.change(body, { target: { value: '修正文案' } });
    fireEvent.click(screen.getByRole('button', { name: '儲存訊息內容' }));
    await screen.findByText('通知訊息內容已成功儲存！');
    expect(update).toHaveBeenCalledExactlyOnceWith('structured', {
      content: '{"body":"修正文案"}', expected_revision: 2,
    });
  });
});
