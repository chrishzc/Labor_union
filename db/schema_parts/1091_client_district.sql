-- Store editable Hsinchu citizen district separately from raw city/address.
ALTER TABLE clients
    ADD COLUMN district VARCHAR(20) NULL COMMENT '區域（僅市民案件：東區/北區/香山）';
