import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import {
  sharedShiftTemplatesClient,
  type SharedShiftTemplate,
  type SharedShiftTemplatesView,
} from '../api/orders/shared_shift_templates_client';
import './SharedShiftTemplatesDialog.css';

interface Props {
  locked: boolean;
  onApply: (template: SharedShiftTemplate) => void;
  onClose: () => void;
  validateWindow: (start: string, end: string, offset: '0' | '1') => string | null;
}
const blank = (): SharedShiftTemplate => ({ name: '', start_time: '', end_time: '', end_day_offset: 0 });

export default function SharedShiftTemplatesDialog({ locked, onApply, onClose, validateWindow }: Props) {
  const title = useId();
  const ref = useRef<HTMLDialogElement>(null);
  const saving = useRef(false);
  const [view, setView] = useState<SharedShiftTemplatesView | null>(null);
  const [loadVersion, reload] = useState(0);
  const [loading, setLoading] = useState(true);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const [status, setStatus] = useState('');
  const [draft, setDraft] = useState<SharedShiftTemplate | null>(null);
  const [index, setIndex] = useState<number | null>(null);
  const [remove, setRemove] = useState<number | null>(null);

  useEffect(() => {
    const dialog = ref.current;
    if (dialog && !dialog.open) dialog.showModal();
    return () => { if (dialog?.open) dialog.close(); };
  }, []);

  useEffect(() => {
    const abort = new AbortController();
    let active = true;
    setLoading(true);
    setError('');
    sharedShiftTemplatesClient.query(abort.signal).then(
      result => { if (active) { setView(result); setLoading(false); } },
      () => { if (active) { setError('共用模板無法載入，請重試。'); setLoading(false); } },
    );
    return () => { active = false; abort.abort(); };
  }, [loadVersion]);

  const close = () => { if (!saving.current) onClose(); };
  const edit = (i: number | null) => {
    setRemove(null);
    setIndex(i);
    setDraft(i === null ? blank() : { ...view!.templates[i] });
    setError('');
    setStatus('');
  };
  const persist = async (values: SharedShiftTemplate[]) => {
    if (!view?.can_manage || saving.current) return;
    saving.current = true;
    setPending(true);
    setError('');
    setStatus('');
    try {
      const result = await sharedShiftTemplatesClient.replace(view.version, values);
      setView(result);
      setDraft(null);
      setRemove(null);
      setStatus('已儲存共用模板。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '共用模板未儲存。');
    } finally {
      saving.current = false;
      setPending(false);
    }
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    event.stopPropagation();
    if (!draft || !view) return;
    const name = draft.name.trim();
    if (!name || !draft.start_time || !draft.end_time) {
      setError('請填寫模板名稱、開始及結束時間。'); return;
    }
    const invalid = validateWindow(draft.start_time, draft.end_time, draft.end_day_offset ? '1' : '0');
    if (invalid) { setError(invalid); return; }
    if (view.templates.some((item, i) => i !== index && item.name.toLocaleLowerCase() === name.toLocaleLowerCase())) {
      setError('模板名稱已存在。'); return;
    }
    const values = [...view.templates];
    const value = { ...draft, name };
    if (index === null) values.push(value);
    else values[index] = value;
    void persist(values);
  };

  return (
    <dialog ref={ref} aria-labelledby={title} className="shared-shift-templates"
      onCancel={(event) => { event.preventDefault(); close(); }}>
      <header className="shared-shift-templates__header">
        <div><h2 id={title}>自訂模板</h2><p>工會共用模板。套用只帶入本案草稿，不會儲存案件。</p></div>
        <button type="button" disabled={pending} aria-label="關閉模板管理" onClick={close}>✕</button>
      </header>
      <div className="shared-shift-templates__body">
        {loading && <p role="status">載入共用模板中…</p>}
        {error && <div className="shared-shift-templates__error">
          <p role="alert">{error}</p>
          <button type="button" disabled={pending || loading} onClick={() => reload(value => value + 1)}>重新讀取</button>
        </div>}
        {view && <>
          <div className="shared-shift-templates__row">
            <strong>共用模板</strong>
            {view.can_manage
              ? <button type="button" className="btn-secondary-action" disabled={pending || loading || view.templates.length >= 30}
                  onClick={() => edit(null)}>＋ 新增模板</button>
              : <span>僅管理員可修改</span>}
          </div>
          {view.templates.length === 0 && <p>目前沒有共用模板。系統預設班次仍可使用。</p>}
          {view.templates.map((item, i) => (
            <div className="shared-shift-templates__row shared-shift-templates__item" key={item.name}>
              <div><strong>{item.name}</strong><p>{item.start_time}–{item.end_day_offset ? '隔日 ' : ''}{item.end_time}</p></div>
              <div className="shared-shift-templates__actions">
                <button type="button" className="btn-primary" disabled={pending || loading || locked}
                  aria-label={`套用 ${item.name}`} onClick={() => { if (!locked) { onApply(item); close(); } }}>套用</button>
                {view.can_manage && <>
                  <button type="button" disabled={pending || loading} aria-label={`編輯 ${item.name}`} onClick={() => edit(i)}>編輯</button>
                  <button type="button" disabled={pending || loading} aria-label={`刪除 ${item.name}`}
                    onClick={() => { setDraft(null); setRemove(i); setError(''); setStatus(''); }}>刪除</button>
                </>}
              </div>
            </div>
          ))}
        </>}
        {draft && view?.can_manage && <form className="shared-shift-templates__edit" onSubmit={submit}>
          <fieldset disabled={pending || loading}>
            <label className="shared-shift-templates__wide">模板名稱
              <input required maxLength={40} value={draft.name} onChange={e => setDraft({ ...draft, name: e.target.value })} /></label>
            <label>模板開始時間
              <input required type="time" value={draft.start_time} onChange={e => setDraft({ ...draft, start_time: e.target.value })} /></label>
            <label>模板結束時間
              <input required type="time" value={draft.end_time} onChange={e => setDraft({ ...draft, end_time: e.target.value })} /></label>
            <label className="shared-shift-templates__wide shared-shift-templates__check">
              <input type="checkbox" checked={draft.end_day_offset === 1}
                onChange={e => setDraft({ ...draft, end_day_offset: e.target.checked ? 1 : 0 })} />結束時間跨到隔日</label>
            <div className="shared-shift-templates__actions shared-shift-templates__wide">
              <button type="button" onClick={() => setDraft(null)}>取消</button><button type="submit">儲存模板</button>
            </div>
          </fieldset>
        </form>}
        {remove !== null && view?.can_manage && view.templates[remove] && <div className="shared-shift-templates__edit">
          <p>刪除「{view.templates[remove].name}」？既有案件不會變更。</p>
          <div className="shared-shift-templates__actions">
            <button type="button" disabled={pending} onClick={() => setRemove(null)}>取消</button>
            <button type="button" disabled={pending || loading}
              onClick={() => void persist(view.templates.filter((_, i) => i !== remove))}>確認刪除</button>
          </div>
        </div>}
        {status && <p role="status">{status}</p>}
      </div>
      <footer><span>系統預設班次不受影響。</span><button type="button" disabled={pending} onClick={close}>關閉</button></footer>
    </dialog>
  );
}
