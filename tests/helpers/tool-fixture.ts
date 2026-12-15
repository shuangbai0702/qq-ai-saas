import assert from 'node:assert/strict';

export function present<T>(value:T):NonNullable<T>{
 assert.ok(value!==null&&value!==undefined,'Expected the original job or receipt to exist');
 return value;
}

export function expectFields(value:unknown){
 assert.ok(value&&typeof value==='object'&&!Array.isArray(value),'Expected structured tool data');
 return value as Record<string,any>;
}
