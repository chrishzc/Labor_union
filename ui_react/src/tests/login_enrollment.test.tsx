import {render,screen,fireEvent,waitFor} from '@testing-library/react';
import {it,expect,vi} from 'vitest';
import {LoginPage} from '../pages/LoginPage';
import {sessionClient,AdminPasswordChallengeResponseSchema} from '../api/auth/session_client';

it('preserves enrollment data, binds via enrollment endpoint and shows recovery codes without login',async()=>{
 const challenge=AdminPasswordChallengeResponseSchema.parse({challenge_type:'mfa_enrollment',challenge_id:'mock-id',challenge_token:'m'.repeat(32),expires_at:new Date(Date.now()+60000).toISOString(),provisioning_uri:'otpauth://totp/mock?secret=JBSWY3DPEHPK3PXP'});
 expect(challenge.provisioning_uri).toContain('otpauth:');
 expect(AdminPasswordChallengeResponseSchema.safeParse({...challenge,provisioning_uri:null}).success).toBe(false);
 vi.spyOn(sessionClient,'issuePasswordChallenge').mockResolvedValue(challenge);
 const verify=vi.spyOn(sessionClient,'verifyEnrollment').mockResolvedValue({recovery_codes:['MOCK-RECOVERY']});
 const login=vi.fn();
 render(<LoginPage onLoginSuccess={login}/>);
 fireEvent.change(screen.getByLabelText('密碼 (Password)'),{target:{value:'mock-password'}});
 fireEvent.click(screen.getByRole('button',{name:/下一步/}));
 await screen.findByRole('heading',{name:'綁定您的驗證器'});
 expect(screen.getByRole('img',{name:'驗證器綁定 QR Code'}).tagName.toLowerCase()).toBe('svg');
 const summary=screen.getByText('無法掃描？手動輸入設定金鑰');
 expect(summary.closest('details')).toHaveClass('ui-collapsible-section');
 fireEvent.click(summary);
 expect(screen.getByLabelText('設定金鑰（請勿分享）')).toHaveValue('JBSWY3DPEHPK3PXP');
 fireEvent.change(screen.getByLabelText('六位數驗證碼'),{target:{value:'123456'}});
 fireEvent.click(screen.getByRole('button',{name:'確認綁定驗證器'}));
 await screen.findByRole('heading',{name:'驗證器綁定完成'});
 expect(verify).toHaveBeenCalledWith('mock-id','m'.repeat(32),'123456');
 expect(login).not.toHaveBeenCalled();
 expect(screen.queryByLabelText('設定金鑰（請勿分享）')).toBeNull();
 fireEvent.click(screen.getByRole('button',{name:'已保存復原碼，返回登入'}));
 await waitFor(()=>expect(screen.queryByText('MOCK-RECOVERY')).toBeNull());
 vi.restoreAllMocks();
});

it('renders expired initial enrollment inside a shared alert without retrying verification',()=>{
 const challenge=AdminPasswordChallengeResponseSchema.parse({challenge_type:'mfa_enrollment',challenge_id:'mock-id',challenge_token:'m'.repeat(32),expires_at:new Date(Date.now()-60000).toISOString(),provisioning_uri:'otpauth://totp/mock?secret=JBSWY3DPEHPK3PXP'});
 const verify=vi.spyOn(sessionClient,'verifyEnrollment');
 render(<LoginPage initialEnrollment={{username:'mock',challenge}}/>);
 fireEvent.change(screen.getByLabelText('六位數驗證碼'),{target:{value:'123456'}});
 fireEvent.click(screen.getByRole('button',{name:'確認綁定驗證器'}));
 const alert=screen.getByRole('alert');
 expect(alert).toHaveClass('ui-feedback-banner--error');
 expect(alert).toContainElement(screen.getByRole('heading',{name:'初始設定已逾時'}));
 expect(verify).not.toHaveBeenCalled();
 vi.restoreAllMocks();
});
