// Тексты диагнозов. Ядро отдаёт код и числа, предложение пишется здесь, на границе
// (04-planning-pipeline.md, «Предупреждения и диагнозы — коды, а не строки»).
// Код без шаблона не теряется: он показывается как есть вместе с payload.
import { formatMoney } from './api.js'

const rub = (value) => `${formatMoney(value)} ₽`
const grams = (value) => `${formatMoney(value)} г`

const VERDICT = {
  infeasible: 'невозможно',
  lean: 'только самые выгодные позиции',
  normal: 'нормальная зона',
  premium: 'премиальный состав',
  excess: 'бюджет избыточен для этой граммовки',
  no_pool: 'в каталоге нет пула',
}

export function verdictTitle(verdict) {
  return VERDICT[verdict] ?? verdict
}

const TEXTS = {
  INFEASIBLE_BRIEF: (p) =>
    `Бриф недостижим: ${p.target_specific_base} ₽/г ниже самых дешёвых 5% каталога. ` +
    `При ${grams(p.grams_per_guest)}/гость нужно не меньше ${rub(p.budget_per_guest_minimum)}/гость ` +
    `(средний уровень — ${rub(p.budget_per_guest_median)}), либо при этом бюджете реально ` +
    `${grams(p.grams_per_guest_minimum)}/гость.`,
  FOOD_BUDGET_EXHAUSTED: (p) =>
    `Операционные расходы ${rub(p.ops_total)} съедают весь бюджет ${rub(p.budget_total)}: ` +
    `на еду не хватает ${rub(p.short_by)}. Поднять бюджет или убрать статьи резерва.`,
  FEASIBILITY_LEAN: (p) =>
    `${p.target_specific_base} ₽/г — только самые выгодные позиции, состав будет однообразным. ` +
    `Средний уровень: ${rub(p.budget_per_guest_median)}/гость или ${grams(p.grams_per_guest_median)}/гость за эти деньги.`,
  FEASIBILITY_PREMIUM: (p) =>
    `${p.target_specific_base} ₽/г — премиальный состав. За те же деньги можно дать ` +
    `${grams(p.grams_per_guest_median)}/гость среднего уровня.`,
  FEASIBILITY_EXCESS: (p) =>
    `Бюджет избыточен для ${grams(p.grams_per_guest)}/гость: либо поднять граммовку до ` +
    `${grams(p.grams_per_guest_median)}/гость, либо меню будет деликатесным.`,
  WEIGHT_UNDER: (p) =>
    `Вес ${grams(p.weight)} ниже коридора на ${grams(p.short_by)} (${p.grams_per_guest} г/гость). ` +
    `Упёрлись в потолок порций: ${(p.slots_at_max ?? []).join(', ') || '—'}. ` +
    `Варианты: +${rub(p.raise_budget_by)} к бюджету либо граммовка ${grams(p.lower_grams_to)}/гость.`,
  WEIGHT_OVER: (p) =>
    `Вес ${grams(p.weight)} выше коридора на ${grams(p.over_by)} (${p.grams_per_guest} г/гость). ` +
    `Упёрлись в минимум порций: ${(p.slots_at_min ?? []).join(', ') || '—'}.`,
  BUDGET_OVER: (p) =>
    `Итог ${rub(p.cost)} выше допуска на ${rub(p.over_by)}. ` +
    `Варианты: поднять бюджет на ${rub(p.raise_budget_by)} либо снизить граммовку на ${grams(p.lower_grams_by)}/гость.`,
  BUDGET_UNDER: (p) =>
    `Итог ${rub(p.cost)} ниже коридора на ${rub(p.under_by)}. ` +
    `Варианты: бюджет ${rub(p.lower_budget_to)} либо +${grams(p.raise_grams_by)}/гость.`,
  SLOT_EMPTY: (p) => `Слот «${p.title}» пуст: в пуле ${p.pool ?? 0}, после запретов ${p.after_filters ?? 0}.`,
  SLOT_THIN: (p) => `Просили ${p.wanted} видов, нашлось ${p.got}.`,
  SLOT_CONFLICT: (p) =>
    `Слот весит ${grams(p.weight)} вместо ${grams(p.weight_target)}: на порцию нужно ` +
    `${grams(p.output_target ?? p.per_item_weight)}, а в пуле ` +
    (p.items ?? []).map((i) => `#${i.item_id} — ${grams(i.output)} × ${i.qty}`).join('; '),
  PORTION_RULE_WEIGHT_LIMIT: (p) =>
    `Граммовка ${grams(p.grams_per_guest)}/гость недостижима: сумма порций категории равна ` +
    `числу гостей, поэтому ${p.categories} категорий дают от ` +
    `${grams(p.reachable_grams_per_guest?.[0])} до ${grams(p.reachable_grams_per_guest?.[1])}/гость. ` +
    `Либо граммовка в этих границах, либо больше категорий в шаблоне.`,
  PORTION_RULE_BUDGET_LIMIT: (p) =>
    `Бюджет ${rub(p.budget_per_guest)}/гость больше, чем этот состав может стоить: ` +
    `${p.categories} категорий по порции на гостя — это от ` +
    `${rub(p.reachable_per_guest?.[0])} до ${rub(p.reachable_per_guest?.[1])}/гость. ` +
    `Либо бюджет в этих границах, либо больше категорий в шаблоне.`,
  COOK_ITEM_WITHOUT_COOK: (p) =>
    `В смете блюдо с выездом повара, а повара в ней нет: ` +
    (p.items ?? []).map((i) => `«${i.name}»`).join(', ') +
    `. Смену повара нужно посчитать отдельно.`,
  SLOT_BAND_RELAXED: (p) =>
    `Коридор ${p.band?.[0]}–${p.band?.[1]} ₽/г не удержан: ` +
    (p.items ?? []).map((i) => `#${i.item_id} (${i.reasons.join(', ')})`).join('; '),
  SLOT_REMOVED: (p) => `Слот «${p.title}» убран запретом «${p.exclusion}», его доля разошлась по остальным.`,
  EXCLUSION_EMPTIED_GROUP: (p) => `Группа «${p.group}» есть в каталоге (${p.in_catalog}), но вся попала под запреты.`,
  SHARED_PLATE_MISSING: (p) => `Блюда в стол «${p.group}» нет в пуле слота — не подставлено.`,
  DRINK_NOT_FOUND: (p) => `Напиток «${p.request}» не найден в каталоге.`,
  ANIMATION_NOT_FOUND: (p) => `Анимация #${p.item_id} не найдена.`,
  RECONCILE_EXHAUSTED: (p) => `Балансировщик исчерпал ${p.steps} шагов.`,
}

export function diagnosticText(diagnostic) {
  const text = TEXTS[diagnostic.code]
  if (!text) return JSON.stringify(diagnostic.payload)
  try {
    return text(diagnostic.payload ?? {})
  } catch {
    return JSON.stringify(diagnostic.payload)
  }
}

export const SEVERITY_CLASS = {
  blocker: 'danger',
  warning: 'warning',
  info: 'secondary',
}

export const INVARIANT_CLASS = {
  ok: 'success',
  diagnosed: 'warning',
  violated: 'danger',
  info: 'secondary',
}
