/** 与原生派发器保持逐字一致的票据标签；业务文案可另行trim，票据不得丢弃空行。 */
(element, field = '') => element.innerText || element.getAttribute('aria-label') || field || '表单';
