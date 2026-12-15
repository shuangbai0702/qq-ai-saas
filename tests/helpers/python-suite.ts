import assert from 'node:assert/strict';

// execFile checks the exit status. Check the runner transcript as well, so
// an empty suite, a skipped case or a different test file cannot pass.
export function assertPythonSuite(output:string,minimum:number,required:string){
 const summary=/^Ran (\d+) tests? in [^\r\n]+\r?\n\s*OK\s*$/m.exec(output);
 assert.ok(summary,'Missing successful unittest summary or skipped tests\n'+output.slice(-1200));
 const cases=[...output.matchAll(/^(test_\w+) \(([^)\r\n]+)\)/gm)];
 assert.ok(Number(summary[1])>=minimum,'Expected at least '+minimum+' tests');
 assert.equal(cases.length,Number(summary[1]),'Unexpected unittest discovery or incomplete verbose report');
 assert.ok(cases.some(([,name])=>name===required),'Missing regression '+required);
}
