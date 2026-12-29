import { useUnsavedDraft } from './UnsavedChanges';
/**
 * File: LineRichMenuDraftSaveActions.tsx
 * Description: 以同一共用草稿執行零寫入檢查、一次點擊保存與重新查詢，不建立發布工作。
 */
import React, { useEffect, useRef, useState } from 'react';
import { Check, RotateCcw, Save } from 'lucide-react';
import type { LineRichMenuDraftClient } from '../api/line_rich_menu_draft/line_rich_menu_draft_client';
import type { RichMenuDraft, RichMenuDraftDefinition, RichMenuDraftApplyRequest } from '../api/line_rich_menu_draft/line_rich_menu_draft_schemas';

interface Props {
  draft: RichMenuDraft;
  definition: RichMenuDraftDefinition;
  client: LineRichMenuDraftClient;
  onApplied: (draft: RichMenuDraft) => void;
  onCancel: () => void;
  onBusyChange: (busy: boolean) => void;
  onReloadRequired: () => void;
  onReloadConflict?: (signal: AbortSignal, discard: boolean) => Promise<'preserved' | 'discarded' | 'cancelled' | 'requires_confirmation'>;
  publicationAction: React.ReactNode;
}

function changedFields(before: RichMenuDraftDefinition, after: RichMenuDraftDefinition): string[] {
  return after.menus.flatMap((menu) => {
    const previous = before.menus.find((item) => item.id === menu.id);
    if (!previous) return [`${menu.name}：新增選單`];
    const result: string[] = [];
    if (previous.name !== menu.name) result.push(`${previous.name}：名稱改為「${menu.name}」`);
    if (previous.chat_bar_text !== menu.chat_bar_text) result.push(`${menu.name}：選單列改為「${menu.chat_bar_text}」`);
    if (previous.appearance?.background_color !== menu.appearance?.background_color) {
      result.push(`${menu.name}：底色 ${previous.appearance?.background_color ?? '預設'} → ${menu.appearance?.background_color ?? '預設'}`);
    }
    if (previous.appearance?.image_mode !== menu.appearance?.image_mode
      || previous.appearance?.image_asset_id !== menu.appearance?.image_asset_id) result.push(`${menu.name}：背景來源已變更`);
    for (const button of menu.buttons) {
      const old = previous.buttons.find((item) => item.id === button.id);
      if (old?.label !== button.label) result.push(`${menu.name}：按鈕「${old?.label ?? '未命名'}」改為「${button.label}」`);
      if (JSON.stringify(old?.action) !== JSON.stringify(button.action)) result.push(`${menu.name}：「${button.label}」點擊動作已變更`);
    }
    return result;
  });
}

export const LineRichMenuDraftSaveActions: React.FC<Props> = ({ draft, definition, client, onApplied, onCancel, onBusyChange, onReloadRequired, onReloadConflict, publicationAction }) => {
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const [stale, setStale] = useState(false);
  const [reloadDiscardRequired, setReloadDiscardRequired] = useState(false);
  const request = useRef<AbortController | null>(null);
  const intent = useRef<{ signature: string; command: RichMenuDraftApplyRequest } | null>(null);
  const dirty = JSON.stringify(definition) !== JSON.stringify(draft.definition);

  useEffect(() => () => request.current?.abort(), []);

  const start = () => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    onBusyChange(true);
    setMessage(null);
    setFailed(false);
    return controller;
  };
  const finish = (controller: AbortController) => {
    if (!controller.signal.aborted) { setBusy(false); onBusyChange(false); }
  };
  const apply = async () => {
    if (busy || !dirty || stale) return;
    const controller = start();
    try {
      const signature = JSON.stringify([draft.revision, definition, reason.trim()]);
      if (intent.current?.signature !== signature) {
        const preview = await client.preview({ expected_revision: draft.revision, definition }, { signal: controller.signal });
        if (controller.signal.aborted) return;
        if (preview.before_revision !== draft.revision) throw new Error('草稿版本已變更，請重新載入後再儲存。');
        const key = `rich-menu-draft-${crypto.randomUUID()}`;
        intent.current = { signature, command: {
          expected_revision: preview.before_revision,
          definition: preview.normalized_definition,
          preview_fingerprint: preview.preview_fingerprint,
          reason: reason.trim(), idempotency_key: key, correlation_id: key,
        } };
      }
      const command = intent.current.command;
      onReloadRequired();
      const result = await client.apply(command, { signal: controller.signal });
      const reloaded = await client.query({ signal: controller.signal });
      if (controller.signal.aborted) return;
      if (reloaded.revision !== result.receipt.committed_revision
        || JSON.stringify(reloaded.definition) !== JSON.stringify(command.definition)) {
        throw new Error('草稿已儲存，但重新載入的內容不同。請重新整理並查詢目前版本；暫不發布。');
      }
      intent.current = null;
      onApplied(reloaded);
      setReason('');
      setMessage('草稿已儲存並重新載入；尚未發布至 LINE。');
    } catch (error) {
      if (!controller.signal.aborted) {
        const detail = error instanceof Error ? error.message : '草稿儲存或重新載入失敗，請查詢目前版本後再試。';
        const conflict = /草稿已被(?:其他人)?更新|草稿版本已變更|預覽內容已過期或變更/.test(detail);
        setStale(conflict);
        if (conflict) onReloadRequired();
        setFailed(true);
        setMessage(conflict ? `${detail} 資料已更新，請重新載入；若其他人已修改選單，必須先確認是否放棄目前草稿。` : detail);
      }
    } finally { finish(controller); }
  };
  const reloadConflict = async (discard = false) => {
    if (!onReloadConflict || busy) return;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    onBusyChange(true);
    try {
      const result = await onReloadConflict(controller.signal, discard);
      if (controller.signal.aborted) return;
      if (result === 'cancelled') return;
      if (result === 'requires_confirmation') {
        setReloadDiscardRequired(true);
        setMessage('最新選單已被其他人修改。重新載入會放棄目前未儲存的草稿及備註。');
        return;
      }
      setReloadDiscardRequired(false);
      intent.current = null;
      setStale(false);
      setFailed(false);
      if (result === 'discarded') setReason('');
      setMessage(result === 'preserved' ? '已重新載入，原輸入已保留。請再次確認儲存。' : '已重新載入最新選單。');
    } catch {
      if (!controller.signal.aborted) setMessage('重新載入失敗，原草稿仍保留，請稍後重試。');
    } finally {
      finish(controller);
    }
  };
  const changes = changedFields(draft.definition, definition);
  useUnsavedDraft('圖文選單草稿', { '變更內容': dirty && !changes.length ? ['選單定義已變更'] : changes, '原因': reason }, { baseline: { '變更內容': [], '原因': '' }, busy, save: dirty && !stale ? apply : undefined,
    discard: () => { onCancel(); setMessage(null); setReason(''); } });


  return <>
    {message && <div className={failed ? `line-error richmenu-save-message ${stale ? 'inline-alert-row' : ''}` : 'richmenu-save-message'} role={failed ? 'alert' : 'status'}>
      <span>{message}</span>
      {stale && onReloadConflict && (reloadDiscardRequired ? <>
        <button type="button" className="line-secondary-btn" disabled={busy} onClick={() => { setReloadDiscardRequired(false); setMessage('已取消重新載入，原草稿仍保留；重新載入後才能儲存。'); }}>保留原輸入</button>
        <button type="button" className="line-primary-btn" disabled={busy} onClick={() => void reloadConflict(true)}>放棄變更並重新載入</button>
      </> : <button type="button" className="line-secondary-btn" disabled={busy} onClick={() => void reloadConflict()}>重新載入</button>)}
    </div>}
    <label className="richmenu-form-field"><span>備註（選填）</span><input className="richmenu-form-input" maxLength={500} value={reason} disabled={busy} onChange={(event) => setReason(event.target.value)} /></label>
    <div className="richmenu-save-footer">
      <span className="richmenu-save-state" role="status"><Check aria-hidden="true" />{dirty ? '尚有未儲存的修改' : '草稿已載入'}</span>
      <div className="richmenu-save-buttons">
        <button type="button" className="line-secondary-btn" disabled={!dirty || busy} onClick={() => { onCancel(); if (!stale) setMessage(null); setReason(''); }}><RotateCcw aria-hidden="true" />取消修改</button>
        <button type="button" className="line-primary-btn" disabled={!dirty || busy || stale} onClick={() => void apply()}><Save aria-hidden="true" />{busy ? '處理中…' : '儲存草稿'}</button>
        {publicationAction}
      </div>
    </div>

  </>;
};
