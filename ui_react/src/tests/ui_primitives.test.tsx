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
      <div role="alert" data-outside="true">外部</div><details data-outside="true"><summary>外部</summary></details>
      {[<main key="main" />, <div key="order" className="order-case-page" />, <div key="drawer" className="drawer-body" />].map(wrapper => {
        // Render the same native element shapes in all three production scopes.
        const children = <><div role="alert" data-expected="true">錯誤</div><div role="status" data-expected="true">狀態</div><details data-expected="true"><summary>折疊</summary></details>
          <div role="alert" className="custom" data-excluded="true">既有錯誤</div><div role="status" className="custom" data-excluded="true">既有狀態</div><details className="custom" data-excluded="true"><summary>既有折疊</summary></details></>;
        return wrapper.type === 'main' ? <main key={wrapper.key}>{children}</main> : <div key={wrapper.key} className={wrapper.props.className}>{children}</div>;
      })}
    </>);
    const selectors = styles.split('\n').map(line => line.trim().replace(/[, {]+$/, '')).filter(selector =>
      selector.startsWith(':is(main, .order-case-page, .drawer-body)') && selector.endsWith(':not([class])'));
    const matches = new Set(selectors.flatMap(selector => [...container.querySelectorAll(selector)]));
    expect(readFileSync('src/main.tsx', 'utf8')).toContain("import './components/ui/ui_primitives.css';");
    expect(selectors.length).toBeGreaterThanOrEqual(3);
    expect(matches.size).toBe(9);
    expect([...matches].every(element => element.getAttribute('data-expected') === 'true')).toBe(true);
  });
});
