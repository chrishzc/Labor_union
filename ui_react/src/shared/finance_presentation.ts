export const collectionStageLabels = {
  deposit: '訂金',
  first: '第一期',
  second: '第二期',
} as const;

export function financeMoney(value: number | bigint | null | undefined): string {
  return value == null ? '待確認' : `NT$ ${value.toLocaleString('zh-TW')}`;
}
