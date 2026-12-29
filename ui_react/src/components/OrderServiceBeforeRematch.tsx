import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import {
  createServiceBeforeRematchCommand,
  isServiceBeforeRematchRejected,
  serviceBeforeRematchClient,
  type ServiceBeforeRematchCommand,
  type ServiceBeforeRematchPreview,
  type ServiceBeforeRematchReceipt,
} from '../api/orders/service_before_rematch_client';
import { getAdminSessionScopeRevision, subscribeAdminSessionScope } from '../api/auth/session_client';
import { ApiHttpError } from '../api/shared/typed_errors';
import { CandidateInquiryDialog } from './CandidateInquiryDialog';

type RematchState =
  | { kind: 'loading' }
  | { kind: 'preview_failed'; message: string }
  | { kind: 'ready'; preview: ServiceBeforeRematchPreview; scope: string }
  | { kind: 'working'; message: string }
  | { kind: 'unknown'; command: ServiceBeforeRematchCommand; scope: string; message: string }
  | { kind: 'refresh_failed'; receipt: ServiceBeforeRematchReceipt; scope: string };

interface OrderServiceBeforeRematchProps {
  caseNo: string;
  requireUnsigned?: boolean;
  onClose: () => void;
  onObserved: (receipt: ServiceBeforeRematchReceipt) => void | Promise<void>;
  onBusyChange: (busy: boolean) => void;
}

function permissionMessage(error: unknown): string | undefined {
  if (!(error instanceof ApiHttpError)) return;
  if (error.status === 401) return '登入已失效，請重新登入後再查。';
  if (error.status === 403) return '目前無權限辦理此案，請向管理員確認權限。';
  if (error.code === 'service_before_rematch_in_service') return '本案已進入服務中，請回到多月嫂排班調整後續服務日。';
  if (error.code === 'service_before_rematch_signing_protected') return '本案已有正式簽署或服務承諾，請先至契約與簽署核對；未執行重新媒合。';
  if (error.code === 'service_before_rematch_assignment_present') return '本案已有正式指派，請重新讀取並使用正式服務前換人入口。';
  if (error.code === 'service_before_rematch_recommendation_unavailable') return '目前已無適用的原推薦方案，請重新讀取案件進度。';
  if (error.code === 'service_before_rematch_signback_conflict') return '原簽回的文件或回執資料不一致，換人未提交。';
}

export function OrderServiceBeforeRematch({ caseNo, requireUnsigned = false, onClose, onObserved, onBusyChange }: OrderServiceBeforeRematchProps) {
  const [state, setState] = useState<RematchState>({ kind: 'loading' });
  const [previewRevision, setPreviewRevision] = useState(0);
  const sessionScope = useSyncExternalStore(subscribeAdminSessionScope, getAdminSessionScopeRevision);
  const scope = JSON.stringify([caseNo, requireUnsigned, sessionScope]);
  const currentScope = useRef(scope);
  currentScope.current = scope;
  const mounted = useRef(false);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const sameAuthorityScope = () => currentScope.current === scope && getAdminSessionScopeRevision() === sessionScope;
  const scopeMatches = () => mounted.current && sameAuthorityScope();
  const requestInFlight = useRef<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setState({ kind: 'loading' });
    const request = requireUnsigned ? serviceBeforeRematchClient.preview(caseNo, controller.signal, true) : serviceBeforeRematchClient.preview(caseNo, controller.signal);
    void request.then(
      preview => {
        if (!controller.signal.aborted && scopeMatches()) {
          if (requireUnsigned && preview.signed_document_count > 0) setState({ kind: 'preview_failed', message: '本案已有簽回文件，請先至契約與簽署核對；未執行重新媒合。' });
          else setState({ kind: 'ready', preview, scope });
        }
      },
      error => {
        if (!controller.signal.aborted && scopeMatches()) {
          setState({ kind: 'preview_failed', message: permissionMessage(error) ?? '無法讀取換人影響，請重新讀取。' });
        }
      },
    );
    return () => controller.abort();
  }, [scope, previewRevision]);

  function reloadPreview(): void {
    setState({ kind: 'loading' });
    setPreviewRevision(revision => revision + 1);
  }

  async function finish(receipt: ServiceBeforeRematchReceipt): Promise<void> {
    if (!scopeMatches()) return;
    try {
      await onObserved(receipt);
      // Successful parent readback can intentionally unmount this dialog. Release
      // its busy gate even then, but never affect a different case/session scope.
      if (sameAuthorityScope()) onBusyChange(false);
    } catch {
      if (scopeMatches()) setState({ kind: 'refresh_failed', receipt, scope });
    }
  }

  async function confirm(preview: ServiceBeforeRematchPreview): Promise<void> {
    if (requestInFlight.current === scope || !scopeMatches() || state.kind !== 'ready' || state.scope !== scope || preview.case_no !== caseNo) return;
    if (requireUnsigned && preview.signed_document_count > 0) return;
    let command: ServiceBeforeRematchCommand;
    try {
      command = createServiceBeforeRematchCommand();
    } catch {
      setState({ kind: 'preview_failed', message: '此瀏覽器無法建立換人操作，請確認連線後重新讀取。' });
      return;
    }

    requestInFlight.current = scope;
    onBusyChange(true);
    setState({ kind: 'working', message: '正在確認換人…' });
    try {
      const receipt = await (requireUnsigned ? serviceBeforeRematchClient.apply(preview, command, true) : serviceBeforeRematchClient.apply(preview, command));
      await finish(receipt);
    } catch (error) {
      if (!scopeMatches()) return;
      if (isServiceBeforeRematchRejected(error)) {
        const message = permissionMessage(error) ?? '換人未生效。請重新讀取案件，確認目前仍可辦理服務前換人。';
        setState({ kind: 'preview_failed', message });
        onBusyChange(false);
      } else {
        setState({ kind: 'unknown', command, scope, message: '尚未確認換人結果，請查核原操作。' });
      }
    } finally {
      if (requestInFlight.current === scope) requestInFlight.current = null;
    }
  }

  async function checkResult(command: ServiceBeforeRematchCommand): Promise<void> {
    if (requestInFlight.current === scope || !scopeMatches() || state.kind !== 'unknown' || state.scope !== scope) return;
    requestInFlight.current = scope;
    setState({ kind: 'working', message: '正在查核原操作…' });
    try {
      const receipt = await serviceBeforeRematchClient.result(caseNo, command);
      await finish(receipt);
    } catch (error) {
      if (!scopeMatches()) return;
      const message = permissionMessage(error) ?? (error instanceof ApiHttpError && error.status === 404
        ? '尚未查到原操作收據，請稍後再查。'
        : '無法讀取原操作結果，請稍後再查。');
      setState({ kind: 'unknown', command, scope, message });
    } finally {
      if (requestInFlight.current === scope) requestInFlight.current = null;
    }
  }

  async function retryRefresh(receipt: ServiceBeforeRematchReceipt): Promise<void> {
    if (requestInFlight.current === scope || !scopeMatches() || state.kind !== 'refresh_failed' || state.scope !== scope) return;
    requestInFlight.current = scope;
    setState({ kind: 'working', message: '正在讀取候選月嫂…' });
    try {
      await finish(receipt);
    } finally {
      if (requestInFlight.current === scope) requestInFlight.current = null;
    }
  }

  const busy = state.kind === 'working' || state.kind === 'unknown' || state.kind === 'refresh_failed';
  return <CandidateInquiryDialog title="服務前更換月嫂" busy={busy} onClose={onClose}>
    <div className="candidate-inquiry-dialog-content">
      {state.kind === 'loading' && <p role="status">正在讀取換人影響…</p>}
      {state.kind === 'working' && <p role="status">{state.message}</p>}
      {(state.kind === 'preview_failed' || state.kind === 'unknown') && <p role="alert">{state.message}</p>}
      {state.kind === 'refresh_failed' && <p role="alert">換人已生效，候選月嫂載入失敗。請重新讀取候選月嫂。</p>}
      {state.kind === 'ready' && <>
        <p>確認後，請從候選月嫂重新開始媒合。</p>
        <ul>
          <li>停用原班表及指派，釋放原保留檔期。</li>
          <li>結束原候選與推薦輪次，停用舊回覆及客戶確認。</li>
          {requireUnsigned ? <li>原輪次沒有簽回文件；如新出現正式簽署或服務承諾，操作將停止。</li> : <li>清除原客戶與月嫂的簽回及契約關聯。{state.preview.signed_document_count > 0
            ? `永久刪除原輪次的 ${state.preview.signed_document_count} 份簽回文件。`
            : '原輪次沒有簽回文件。'}</li>}
          <li>已核銷的訂金繼續適用於同一案件。</li>
        </ul>
      </>}
    </div>
    <footer className="candidate-inquiry-dialog-footer">
      {state.kind === 'ready' && <button type="button" className="btn-primary-action" onClick={() => void confirm(state.preview)}>確認換人</button>}
      {state.kind === 'preview_failed' && <button type="button" onClick={reloadPreview}>重新讀取換人影響</button>}
      {state.kind === 'unknown' && <button type="button" className="btn-primary-action" onClick={() => void checkResult(state.command)}>查核原操作</button>}
      {state.kind === 'refresh_failed' && <button type="button" className="btn-primary-action" onClick={() => void retryRefresh(state.receipt)}>重新讀取候選月嫂</button>}
    </footer>
  </CandidateInquiryDialog>;
}
