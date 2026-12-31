// Operate an already signed-in Page. An unattended run cannot request either device.
async function runDiagnostic(page,{scenario='smoke',handy=false,civet=false,timeout=90000,unattended=false}={}){
  if(typeof unattended!=='boolean' || (unattended && (handy || civet)))
    throw Error('An operator must confirm a physical test');
  if(!['smoke','pause','media','tempo','history'].includes(scenario) || typeof handy!=='boolean' || typeof civet!=='boolean')
    throw Error('Unknown diagnostic configuration');
  const form=page.locator('.diagnostic-form');
  await form.locator('[name=scenario]').selectOption(scenario,{timeout:5000});
  await form.locator('[name=handy]').setChecked(handy);
  await form.locator('[name=civet]').setChecked(civet);
  await form.locator('[data-lab-prepare]').click({timeout:5000});
  try{
    if(unattended){
      const stage=page.locator('.diagnostic-stage:not([data-lab-handy]):not([data-lab-civet])');
      await stage.locator('[data-lab-consent]').check({timeout:5000});
      await stage.locator('[data-primary]').click({timeout:5000});
    }
    const result=await page.locator('[data-diagnostic-report]').textContent({timeout});
    return JSON.parse(result);
  }catch(error){
    await page.locator('.lab-stop').click({timeout:1000}).catch(()=>{});
    throw error;
  }
}

module.exports={runDiagnostic};
