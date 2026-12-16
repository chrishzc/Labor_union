"""Legacy LIFF navigation controls. No LINE network, service, or customer data."""
from pathlib import Path
import subprocess


def test_legacy_city_card_cannot_open_non_citizen_registration():
    root = next(parent for parent in Path(__file__).resolve().parents
                if (parent / "line" / "static" / "gateway.html").is_file())
    source = (root / "line" / "static" / "gateway.html").read_text(encoding="utf-8")
    start = source.index("    function createAction(")
    end = source.index("    function navigateTo(", start)
    runner = r"""
const assert = require('node:assert/strict'), vm = require('node:vm');
function check(input, ready=true, preview=false) {
    const navigations=[];
    const document={
        createElement(tag) {
            return {tag,dataset:{},listeners:{},addEventListener(key,fn){this.listeners[key]=fn;},
                    setAttribute(){},append(){}};
        }
    };
    const scope=vm.createContext({
        URL, document, registrationGroups:{citizen:{actions:['registered_city','apply_city']}},
        navigationReady:ready, studioPreview:preview,
        window:{location:{origin:'https://fixture.invalid'}},
        navigateTo(path){navigations.push(path);}
    });
    vm.runInContext(process.argv[2],scope);
    const card=scope.createAction(input);
    if(card.listeners.click)card.listeners.click({preventDefault(){}});
    return {card,navigations};
}
for(const id of ['registered_city','apply_city']) {
    for(const path of ['/line-non-citizen-registration',
                      'https://fixture.invalid/line-non-citizen-registration/?source=legacy',
                      'https://[']) {
        for(const [ready,preview] of [[true,false],[false,false],[false,true]]) {
            const r=check({id,label:'市民入口',path},ready,preview);
            assert.equal(r.card.disabled,true);
            assert.equal(r.card.href,undefined);
            assert.equal(r.card.dataset.navigationPath,undefined);
            assert.equal(r.card.listeners.click,undefined);
            assert.deepEqual(r.navigations,[]);
            assert.match(r.card.textContent,/入口設定異常/);
        }
    }
}
for(const input of [
    {id:'registered_city',path:'/line-bind'},
    {id:'apply_city',path:'https://hsinchu-nanny.hccg.gov.tw/home'},
    {id:'non_citizen_registration',path:'/line-non-citizen-registration'},
    {label:'還沒填',path:'/line-registration?entry=survey_first'}
]) {
    const r=check(input);
    assert.equal(r.card.href,input.path);
    assert.deepEqual(r.navigations,[input.path]);
}
"""
    subprocess.run(["node", "-", source[start:end]], input=runner, text=True, check=True, timeout=10)


if __name__ == "__main__":
    test_legacy_city_card_cannot_open_non_citizen_registration()
