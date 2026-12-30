import { fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { FeedbackBanner, type FeedbackBannerVariant } from '../components/ui/FeedbackBanner';
import { CollapsibleSection } from '../components/ui/CollapsibleSection';
import { readFileSync } from 'node:fs';
const styles = readFileSync('src/components/ui/ui_primitives.css', 'utf8');

describe('共用狀態橫幅／折疊區', () => {
  it.each([['error', 'alert'], ['warning', 'alert'], ['status', 'status'], ['success', 'status']] as const)(
    'variant %s 預設保留 %s 語意', (variant: FeedbackBannerVariant, role) => {
      render(<FeedbackBanner variant={variant} aria-label="狀態資訊">測試內容<button>重新讀取</button></FeedbackBanner>);
      const banner = screen.getByRole(role, { name: '狀態資訊' });
      expect(banner).toHaveClass(`ui-feedback-banner--${variant}`);
      expect(within(banner).getByRole('button', { name: '重新讀取' })).toBeInTheDocument();
    },
  );
  it('黃色提示可以保留既有 status，靜態提示不強行增加 live region', () => {
    render(<><FeedbackBanner variant="warning" role="status">既有狀態</FeedbackBanner>
      <FeedbackBanner variant="warning" role={null}>靜態內容</FeedbackBanner></>);
    expect(screen.getByRole('status')).toHaveTextContent('既有狀態');
    expect(screen.getByText('靜態內容')).not.toHaveAttribute('role');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
  it('原生 details/summary、open、aria、互動與既有 class 保留', () => {
    render(<CollapsibleSection summary="調整寄送訊息" className="custom" open aria-label="調整"><textarea aria-label="備註" /></CollapsibleSection>);
    const summary = screen.getByText('調整寄送訊息');
    const details = summary.parentElement!;
    expect(summary.tagName).toBe('SUMMARY');
    expect(details.tagName).toBe('DETAILS');
    expect(details).toHaveAttribute('open');
    expect(details).toHaveAttribute('aria-label', '調整');
    expect(details).toHaveClass('ui-collapsible-section', 'custom');
    fireEvent.change(screen.getByRole('textbox', { name: '備註' }), { target: { value: '測試' } });
    expect(screen.getByRole('textbox', { name: '備註' })).toHaveValue('測試');
  });
  it('全站裸元素兜底只命中指定容器且不覆寫任一自訂 class', () => {
    const { container } = render(<>
      <div role="alert" data-outside="true">外部</div><p role="alert" data-outside="true">外部</p><p role="status" data-outside="true">外部狀態</p><details data-outside="true"><summary>外部</summary></details>
      {[<main key="main" />, <div key="order" className="order-case-page" />, <div key="drawer" className="drawer-body" />].map(wrapper => {
        // Render the same native element shapes in all three production scopes.
        const children = <><div role="alert" data-expected="true">錯誤</div><div role="status" data-expected="true">狀態</div><p role="alert" data-expected="true">錯誤段落</p><p role="status" data-expected="true">狀態段落</p><details data-expected="true"><summary>折疊</summary></details>
          <div role="alert" className="custom" data-excluded="true">既有錯誤</div><div role="status" className="custom" data-excluded="true">既有狀態</div><p role="alert" className="custom" data-excluded="true">既有錯誤段落</p><p role="status" className="custom" data-excluded="true">既有狀態段落</p><details className="custom" data-excluded="true"><summary>既有折疊</summary></details></>;
        return wrapper.type === 'main' ? <main key={wrapper.key}>{children}</main> : <div key={wrapper.key} className={wrapper.props.className}>{children}</div>;
      })}
    </>);
    const selectors = styles.split('\n').map(line => line.trim().replace(/[, {]+$/, '')).filter(selector =>
      selector.startsWith(':is(main, .order-case-page, .drawer-body)') && selector.endsWith(':not([class])'));
    const matches = new Set(selectors.flatMap(selector => [...container.querySelectorAll(selector)]));
    expect(readFileSync('src/main.tsx', 'utf8')).toContain("import './components/ui/ui_primitives.css';");
    expect(selectors.length).toBeGreaterThanOrEqual(3);
    expect(matches.size).toBe(15);
    expect([...matches].every(element => element.getAttribute('data-expected') === 'true')).toBe(true);
  });
  it('裸 status 是中性色，只有明確 warning 才使用暖黃色；裸 alert 保留左側紅橘邊條', () => {
    const rules = [...styles.matchAll(/([^{}]+)\{([^{}]+)\}/g)];
    const neutral = rules.find(([_, selectors]) => selectors.includes('.ui-feedback-banner--status'));
    const warning = rules.find(([_, selectors]) => selectors.includes('.ui-feedback-banner--warning'));
    const error = rules.find(([_, selectors]) => selectors.includes('.ui-feedback-banner--error'));
    const scope = ':is(main, .order-case-page, .drawer-body) :is(div, p)';
    expect(neutral?.[1]).toContain(scope + '[role="status"]:not([class])');
    expect(neutral?.[2]).toContain('--ui-feedback-bg: #fcfaf7');
    expect(neutral?.[2]).toContain('--ui-feedback-border: #eee5dc');
    expect(neutral?.[2]).toContain('--ui-feedback-color: #65564b');
    expect(warning?.[1]).not.toContain('[role="status"]');
    expect(warning?.[2]).toContain('--ui-feedback-bg: #fffaed');
    expect(error?.[1]).toContain(scope + '[role="alert"]:not([class])');
    expect(error?.[2]).toContain('--ui-feedback-bg: #fff3ed');
    expect(error?.[2]).toContain('border-inline-start: 3px solid #b55a35');
  });

  it('舊全站 alert 強制紅字不覆蓋共用元件與裸 div/p，保留既有其他警示規則', () => {
    const { container } = render(<main className="main-workspace"><div className="order-case-page">
      <FeedbackBanner variant="warning">暖黃警告</FeedbackBanner>
      <FeedbackBanner variant="error">共用錯誤</FeedbackBanner>
      <div role="alert">裸錯誤</div><p role="alert">裸錯誤段落</p>
      <div role="alert" className="legacy-validation" data-legacy="true">既有驗證</div>
      <section role="alert" data-legacy="true">非兜底元素</section>
    </div></main>);
    const master = readFileSync('src/components/MasterLayout.css', 'utf8');
    const legacyRule = [...master.matchAll(/([^{}]+)\{([^{}]+)\}/g)].find(([_, selector, body]) =>
      selector.includes('.main-workspace [role="alert"]') && body.includes('!important'));
    expect(legacyRule).toBeDefined();
    const drawer = readFileSync('src/components/OrderWorkbenchV2Drawer.css', 'utf8');
    const drawerRule = [...drawer.matchAll(/([^{}]+)\{([^{}]+)\}/g)].find(([_, selector, body]) =>
      selector.includes('.order-case-page [role=alert]') && body.includes('background: #fff3ed'));
    expect(drawerRule).toBeDefined();
    for (const rule of [legacyRule, drawerRule]) {
      const affected = [...container.querySelectorAll(rule![1].trim())];
      expect(affected).toHaveLength(2);
      expect(affected.every(element => element.hasAttribute('data-legacy'))).toBe(true);
    }
  });

  it.each([
    ['pages/StaffPage.css', 'staff-drawer-section'],
    ['pages/StaffPage.css', 'staff-drawer-content'],
    ['pages/ClientRosterPage.css', 'client-roster-column-panel'],
    ['components/ServiceStartSubstituteWorkbench.css', 'service-start-workbench'],
  ])('%s 的舊 %s 警示保留自訂樣式而不覆蓋共用配色', (file, scope) => {
    const { container } = render(<main><div className={scope}>
      <FeedbackBanner variant="warning">待確認</FeedbackBanner>
      <FeedbackBanner variant="error">失敗</FeedbackBanner>
      <p role="alert">裸錯誤</p>
      <div role="alert" className="custom-alert" data-legacy="true">自訂錯誤</div>
    </div></main>);
    const css = readFileSync('src/' + file, 'utf8');
    const selectors = [...css.matchAll(/([^{}]+)\{([^{}]+)\}/g)]
      .flatMap(([, selector]) => selector.split(/,\s*\n/).map(s => s.trim()))
      .filter(selector => selector.startsWith('.' + scope + ' [role='));
    expect(selectors.length).toBeGreaterThan(0);
    expect(selectors.flatMap(selector => [...container.querySelectorAll(selector)]))
      .toEqual([container.querySelector('[data-legacy]')]);
  });
});
