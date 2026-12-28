import type { OrderedPricingChoice, OrderedPricingOption } from '../api/orders/ordered_pricing_schemas';
import { OrderedPricingChoiceSchema } from '../api/orders/ordered_pricing_schemas';

const label = (name: string) => name === '非市民' ? '非市民（全額自費）' : name;
const money = (amount: number | undefined) => amount === undefined ? '待核對' : `NT$ ${amount.toLocaleString('zh-TW')}`;

export function choiceForOption(option: OrderedPricingOption, days: number, dailyHours: number | string): OrderedPricingChoice {
  const covered = option.identity_name === '非市民' ? 0 : option.client.covered;
  return {
    service_days: days, daily_hours: String(dailyHours), identity_name: option.identity_name,
    client: { covered, excess: option.client.excess },
    payroll: { covered: option.identity_name === '非市民' ? 0 : option.payroll.covered, excess: option.payroll.excess },
  };
}

export function orderedPlanSignature(choices?: readonly OrderedPricingChoice[] | null) {
  return JSON.stringify((choices ?? []).map(choice => [
    choice.service_days, Number(choice.daily_hours), choice.identity_name,
    choice.client ? [choice.client.covered, choice.client.excess] : null,
    choice.payroll ? [choice.payroll.covered, choice.payroll.excess] : null,
  ]));
}

export function orderedPlanError(choices: readonly OrderedPricingChoice[]): string | null {
  if (!choices.length) return '請至少保留一個服務方案。';
  if (choices.some(choice => !OrderedPricingChoiceSchema.safeParse(choice).success)) {
    return '請確認各方案服務天數、每日時數及時薪。';
  }
  if (choices.some(choice => choice.identity_name === '非市民'
    && (choice.client?.covered !== 0 || choice.payroll?.covered !== 0))) {
    return '非市民服務方案不得使用補助內時薪。';
  }
  if (choices.some(choice => choice.client?.covered !== choice.payroll?.covered)) {
    return '既有政策或方案的客戶與月嫂補助內時薪不一致，請展開費率核對後再儲存。';
  }
  return null;
}

export function orderedPlanSummary(choices: readonly OrderedPricingChoice[]) {
  return {
    serviceDays: choices.reduce((sum, choice) => sum + choice.service_days, 0),
    serviceHours: choices.reduce((sum, choice) => sum + choice.service_days * Number(choice.daily_hours), 0),
  };
}

interface Props {
  choices: OrderedPricingChoice[];
  options: readonly OrderedPricingOption[];
  disabled: boolean;
  canCancel: boolean;
  onChange: (choices: OrderedPricingChoice[]) => void;
  onCancel: () => void;
}

export function OrderedServicePlanFields({ choices, options, disabled, canCancel, onChange, onCancel }: Props) {
  const editable = !disabled && options.length > 0;
  const totals = orderedPlanSummary(choices);
  const update = (index: number, change: Partial<OrderedPricingChoice>) => {
    if (editable) onChange(choices.map((choice, position) => position === index ? { ...choice, ...change } : choice));
  };
  const move = (index: number, direction: -1 | 1) => {
    if (!editable || index + direction < 0 || index + direction >= choices.length) return;
    const next = [...choices];
    [next[index], next[index + direction]] = [next[index + direction], next[index]];
    onChange(next);
  };
  return <section className="order-terms-segments registry-replacement-workflow" aria-label="分段服務與計價" id="registry-continuous-service">
    <h4>分段服務與計價</h4>
    <p className="order-v2-drawer-note">每個方案依既有服務日順序排定。前段天數用完後自動切換下一段，休假不扣服務天數。補助額度依案件原資格合併計算。</p>
    <p className="order-terms-segment-summary">整案合計：{totals.serviceDays} 天／{totals.serviceHours} 小時</p>
    {!options.length && <p role="status">目前無法讀取本案可用計價政策，保留既有方案；請重新讀取後再調整。</p>}
    <div className="order-terms-segment-list">{choices.map((choice, index) => {
      const name = `方案 ${String.fromCharCode(65 + index)}`;
      const option = options.find(item => item.identity_name === choice.identity_name);
      const selfPay = choice.identity_name === '非市民';
      const client = choice.client ?? option?.client;
      const payroll = choice.payroll ?? option?.payroll;
      return <article key={index} className="order-terms-segment-item">
        <div className="order-terms-segment-heading"><h4>{name}</h4><div className="order-terms-segment-actions">
          <button type="button" className="btn-secondary-action order-shift-preset" aria-label={`${name} 上移`} disabled={!editable || index === 0} onClick={() => move(index, -1)}>上移</button>
          <button type="button" className="btn-secondary-action order-shift-preset" aria-label={`${name} 下移`} disabled={!editable || index === choices.length - 1} onClick={() => move(index, 1)}>下移</button>
          <button type="button" className="btn-secondary-action order-shift-preset" aria-label={`移除${name}`} disabled={!editable || choices.length <= 1} onClick={() => onChange(choices.filter((_, position) => position !== index))}>移除方案</button>
        </div></div>
        <div className="order-terms-segment-fields">
          <label>總服務天數<input aria-label={`${name} 總服務天數`} type="number" min="1" step="1" value={choice.service_days || ''} disabled={!editable} onChange={event => update(index, { service_days: Number(event.target.value) })} /></label>
          <label>每日服務時數<input aria-label={`${name} 每日服務時數`} type="number" min="0.5" max="24" step="0.5" value={choice.daily_hours} disabled={!editable} onChange={event => update(index, { daily_hours: event.target.value })} /></label>
          <label>計價政策<select aria-label={`${name} 計價政策`} disabled={!editable} value={choice.identity_name} onChange={event => {
            const selected = options.find(item => item.identity_name === event.target.value);
            if (selected) update(index, choiceForOption(selected, choice.service_days, choice.daily_hours));
          }}>
            {!option && <option value={choice.identity_name} disabled>{label(choice.identity_name)}（既有方案）</option>}
            {options.map(item => <option key={item.identity_name} value={item.identity_name}>{label(item.identity_name)}</option>)}
          </select></label>
        </div>
        <p className="order-v2-drawer-note">{selfPay ? '全額自費' : '補助範圍內'}：客戶計價時薪 {money(selfPay ? client?.excess : client?.covered)} · 月嫂時薪 {money(selfPay ? payroll?.excess : payroll?.covered)}</p>
        {option && !selfPay && <p className="order-v2-drawer-note">案件補助上限：每日 {option.daily_subsidy_hours} 小時／整案 {option.subsidy_hours} 小時（非各方案獨立額度）</p>}
        {client && payroll && <details className="registry-account-disclosure">
          <summary>調整本方案費率（選填）</summary>
          <table className="pricing-table"><thead><tr><th>計價範圍</th><th>客戶時薪（元）</th><th>月嫂時薪（元）</th></tr></thead><tbody>
            {!selfPay && <tr><th>補助範圍內</th>{(['client', 'payroll'] as const).map(owner => <td key={owner}><input type="number" min="0" step="1" value={(owner === 'client' ? client : payroll).covered}
              aria-label={`${name} ${owner === 'client' ? '客戶' : '月嫂'}補助內時薪`} disabled={!editable} onChange={event => {
                const covered = Number(event.target.value);
                update(index, { client: { ...client, covered }, payroll: { ...payroll, covered } });
              }} /></td>)}</tr>}
            <tr><th>{selfPay ? '全額自費' : '補助用盡後'}</th>{(['client', 'payroll'] as const).map(owner => <td key={owner}><input type="number" min="1" step="1" value={(owner === 'client' ? client : payroll).excess || ''}
              aria-label={`${name} ${owner === 'client' ? '客戶' : '月嫂'}自費時薪`} disabled={!editable} onChange={event => {
                update(index, { [owner]: { ...(owner === 'client' ? client : payroll), excess: Number(event.target.value) } });
              }} /></td>)}</tr>
          </tbody></table>
        </details>}
      </article>;
    })}</div>
    <div className="order-terms-segment-actions">
      <button type="button" className="btn-secondary-action order-shift-preset" disabled={!editable} onClick={() => {
        const last = choices.at(-1);
        const option = options.find(item => item.identity_name !== last?.identity_name) ?? options[0];
        if (option && last) onChange([...choices, choiceForOption(option, 1, last.daily_hours)]);
      }}>新增服務方案</button>
      <button type="button" className="btn-secondary-action order-shift-preset" disabled={disabled || !canCancel} onClick={onCancel}>取消方案修改</button>
    </div>
  </section>;
}
