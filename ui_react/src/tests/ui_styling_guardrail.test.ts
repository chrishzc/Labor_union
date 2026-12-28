import { readFileSync, readdirSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import ts from 'typescript';

function read(path: string) {
  return readFileSync(path, 'utf8');
}

function normalize(value: string) {
  return value.trim().replace(/\s+/g, ' ');
}

// Leaf rules also include rules inside media queries. Ignore comments, so a
// sample snippet in a comment cannot satisfy an actual styling contract.
function cssRules(css: string) {
  return Array.from(css.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/([^{}]+)\{([^{}]*)\}/g), ([, selector, declarations]) => ({
    selector: normalize(selector),
    declarations: normalize(declarations),
  }));
}

function requireRule(css: string, selector: string, expected: string[]) {
  const matches = cssRules(css).filter(rule => rule.selector === normalize(selector));
  expect(matches.length, selector).toBeGreaterThan(0);
  const declarations = matches.map(rule => rule.declarations).join(' ');
  for (const property of expected) {
    expect(declarations, selector).toContain(property);
  }
}

const tokensPath = 'src/styles/design-tokens.css';
const normalControls = [
  "input:not([type='checkbox']):not([type='radio']):not([type='range']):not([type='file']):not([type='hidden']):not([class])",
  'select:not([class])',
  'textarea:not([class])',
];

describe('Nurture Core semantic HTML styling guardrails', () => {
  it('sets a nonempty zero-specificity fallback for semantic tables and fieldsets', () => {
    const css = read(tokensPath);
    requireRule(css, ':where(table)', ['width: 100%', 'border-collapse: collapse', 'background: var(--md-sys-color-surface-container)']);
    requireRule(css, ':where(thead th)', ['background: var(--md-sys-color-surface-container-high)', 'font-weight: 700']);
    requireRule(css, ':where(th, td)', ['padding: 10px 12px', 'border-bottom: 1px solid var(--md-sys-color-outline-variant)']);
    requireRule(css, ':where(tbody tr:last-child th, tbody tr:last-child td)', ['border-bottom: 0']);
    requireRule(css, ':where(tbody tr:hover)', ['background: color-mix(']);
    requireRule(css, ':where(fieldset)', ['border: 1px solid var(--md-sys-color-outline-variant)', 'padding: 12px 14px']);
    requireRule(css, ':where(legend)', ['padding: 0 6px', 'font-weight: 700']);
  });

  it('styles unclassified actions in all states without increasing specificity', () => {
    const css = read(tokensPath);
    requireRule(css, ':where(button:not([class]))', ['padding: 7px 14px', 'border: 1px solid var(--md-sys-color-outline)', 'font-size: 0.86rem']);
    requireRule(css, ':where(button:not([class]):hover:not(:disabled))', ['border-color: var(--md-sys-color-primary)', 'color: var(--md-sys-color-primary)']);
    requireRule(css, ':where(button:not([class]):disabled)', ['background: var(--md-sys-color-disabled-container)', 'cursor: not-allowed']);
    // A type-specific font shorthand would otherwise beat every :where font-size.
    requireRule(css, ':where(button, input, select, textarea, summary)', ['font: inherit']);
    const rules = cssRules(css);
    expect(rules.findIndex(rule => rule.selector === ':where(button, input, select, textarea, summary)'))
      .toBeLessThan(rules.findIndex(rule => rule.selector === ':where(button:not([class]))'));
  });

  it('styles ordinary unclassified inputs and leaves special-input affordances alone', () => {
    const css = read(tokensPath);
    requireRule(css, `:where( ${normalControls.join(', ')} )`, ['padding: 7px 10px', 'border: 1px solid var(--md-sys-color-outline)', 'font-size: 0.88rem']);
    requireRule(css, `:where( ${normalControls.map(selector => `${selector}:disabled`).join(', ')} )`, ['background: var(--md-sys-color-disabled-container)', 'cursor: not-allowed']);
  });

  it('keeps the staff secondary actions outlined rather than sharing the primary fill', () => {
    const css = read('src/pages/StaffPage.css');
    requireRule(css, '.staff-primary-btn', ['background: var(--md-sys-color-primary)']);
    requireRule(css, '.staff-secondary-btn', ['background: var(--md-sys-color-surface-container)', 'border: 1px solid var(--md-sys-color-outline)', 'color: var(--md-sys-color-on-surface)']);
    const secondary = cssRules(css).filter(rule => /(?:^|,\s*)\.staff-secondary-btn(?=[:,\s]|$)/.test(rule.selector));
    for (const rule of secondary) {
      expect(rule.declarations, rule.selector).not.toMatch(/background(?:-color)?\s*:\s*var\(--md-sys-color-primary(?:-hover)?\)/);
    }
  });

  it('requires physical page entries to import their own styles', () => {
    // Thin wrappers own no visual layout; the mounted workspace imports it.
    // The cache module is a provider and does not render a page.
    const exceptions = new Map([
      ['admin_operations_view_cache.tsx', null],
      ['ReportsPage.tsx', 'src/components/reports/OperationsReportsWorkspace.tsx'],
      ['ServiceHandoverPage.tsx', 'src/components/ServiceStartSubstituteWorkbench.tsx'],
    ]);
    const missing: string[] = [];
    for (const file of readdirSync('src/pages').filter(path => path.endsWith('.tsx'))) {
      const source = read(`src/pages/${file}`);
      if (exceptions.has(file)) {
        const stylesheetOwner = exceptions.get(file);
        if (stylesheetOwner && !/\bimport\s+['"][^'"]+\.css['"]/.test(read(stylesheetOwner))) {
          missing.push(`${file} → ${stylesheetOwner}`);
        }
        continue;
      }
      if (!/\bimport\s+['"][^'"]+\.css['"]/.test(source)) missing.push(file);
    }
    expect(missing).toEqual([]);
  });

  it('requires styled staff review tables and distinct approval/rejection classes', () => {
    const source = read('src/components/StaffProfileChangeReview.tsx');
    const tree = ts.createSourceFile('StaffProfileChangeReview.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    const tables: ts.JsxOpeningLikeElement[] = [];
    const buttons: ts.JsxOpeningLikeElement[] = [];
    function visit(node: ts.Node) {
      if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
        if (node.tagName.getText(tree) === 'table') tables.push(node);
        if (node.tagName.getText(tree) === 'button') buttons.push(node);
      }
      ts.forEachChild(node, visit);
    }
    visit(tree);
    function attributeText(node: ts.JsxOpeningLikeElement, attribute: string) {
      return node.attributes.properties
        .find((property): property is ts.JsxAttribute => ts.isJsxAttribute(property) && property.name.getText(tree) === attribute)
        ?.initializer?.getText(tree) ?? '';
    }
    expect(tables.length).toBeGreaterThan(0);
    for (const table of tables) {
      expect(attributeText(table, 'className')).toContain('staff-web-table');
    }
    for (const [action, className] of [['approve', 'staff-primary-btn'], ['reject', 'staff-secondary-btn']]) {
      const button = buttons.find(node => attributeText(node, 'onClick').includes(`decide('${action}')`));
      expect(button, action).toBeDefined();
      expect(attributeText(button!, 'className'), action).toContain(className);
    }
  });
});
