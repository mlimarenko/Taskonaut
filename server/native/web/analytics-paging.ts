export function pageBounds(offset: number, limit: number, total: number, shown: number) {
  const hasRows = shown > 0 && offset < total
  return {
    start: hasRows ? offset + 1 : 0,
    end: hasRows ? Math.min(offset + shown, total) : 0,
    previous: offset > 0 && total > 0,
    next: offset + limit < total,
  }
}

export function availableOffset(offset: number, limit: number, total: number): number {
  if (limit <= 0 || total <= 0) return 0
  return offset < total ? offset : Math.floor((total - 1) / limit) * limit
}
